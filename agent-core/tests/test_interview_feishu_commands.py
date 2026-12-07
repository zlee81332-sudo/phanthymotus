"""Deterministic SDK command ingress; all identities and sends are synthetic."""
import asyncio
import json
import types
import subprocess
import sys
import tempfile
import sqlite3
from contextlib import closing
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

import test_interview_self_management as fixtures
from interview_feishu_commands import FeishuCommands, from_config, parse_command


class FeishuCommandTests(unittest.IsolatedAsyncioTestCase):
    enroll = fixtures.SelfManagement.enroll
    scalar = fixtures.SelfManagement.scalar

    async def asyncSetUp(self):
        fixtures.SelfManagement.setUp(self)
        self.route = dict(channel_id='channel-a', tenant_id='tenant-a', app_id='cli_a')
        self.handler = FeishuCommands(self.service, [self.route])
        self.channel = types.SimpleNamespace(channel_id='channel-a', platform='feishu',
                                             config={'app_id': 'cli_a'}, send_interview_notice=AsyncMock())
        self.counter = 0
        self.addAsyncCleanup(self.handler.stop)

    def raw(self, text, **changes):
        self.counter += 1
        return dict(dict(app_id='cli_a', tenant_id='tenant-a', event_type='im.message.receive_v1',
                         sender_tenant='external-person-tenant', sender_open_id=self.examiner.examiner_ref,
                         sender_id=self.examiner.examiner_ref, sender_type='user', chat_type='p2p',
                         message_type='text', message_id=f'om_command{self.counter}',
                         create_time=str(int(self.now * 1000)), content=json.dumps({'text': text})), **changes)

    async def send(self, text, **changes):
        raw = self.raw(text, **changes)
        self.assertTrue(await self.handler.handle(self.channel, raw))
        return self.channel.send_interview_notice.await_args.args[1]

    def latest(self):
        return self.service.list_sessions(self.examiner)[0]

    async def create(self):
        await self.send('面试 建场 assistant-a')
        return self.latest()['session_id']

    async def test_full_command_flow_with_fixed_recipient(self):
        sid = await self.create()
        await self.send(f'面试 设时 {sid} 2')
        await self.send(f'面试 开始 {sid}')
        self.now += 20
        self.assertIn('剩余 100 秒', await self.send(f'面试 状态 {sid}'))
        self.assertIn(sid, await self.send('面试 列表'))
        await self.send(f'面试 结束 {sid}')
        self.assertEqual(self.latest()['state'], 'ENDED')
        for call in self.channel.send_interview_notice.await_args_list:
            self.assertEqual(call.args[0], self.examiner.examiner_ref)
            self.assertEqual(call.kwargs, {'expected_app_id': 'cli_a'})
            self.assertEqual(len(call.args[2]), 32)

    async def test_duplicate_create_and_start_survive_new_handler(self):
        raw = self.raw('面试 建场 assistant-a')
        await self.handler.handle(self.channel, raw)
        sid = self.latest()['session_id']
        await self.handler.handle(self.channel, raw)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 1)
        await self.send(f'面试 设时 {sid} 1')
        start = self.raw(f'面试 开始 {sid}')
        await self.handler.handle(self.channel, start)
        deadline = self.latest()['deadline_at']
        self.now += 10
        restarted = FeishuCommands(self.service, [self.route])
        await restarted.handle(self.channel, start)
        self.assertEqual(self.latest()['deadline_at'], deadline)
        self.assertIn('未重复执行', self.channel.send_interview_notice.await_args.args[1])
        await restarted.stop()

    async def test_same_app_event_on_another_channel_reuses_original_scene(self):
        raw = self.raw('面试 建场 assistant-a')
        await self.handler.handle(self.channel, raw)
        sid = self.latest()['session_id']
        await self.send(f'面试 结束 {sid}')
        another = dict(self.route, channel_id='channel-b')
        handler = FeishuCommands(self.service, [another])
        channel = types.SimpleNamespace(channel_id='channel-b', platform='feishu',
                                        config={'app_id': 'cli_a'}, send_interview_notice=AsyncMock())
        await handler.handle(channel, raw)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 1)
        self.assertIn(sid, channel.send_interview_notice.await_args.args[1])
        await handler.stop()

    async def test_same_message_cannot_change_payload(self):
        raw = self.raw('面试 建场 assistant-a')
        await self.handler.handle(self.channel, raw)
        raw['content'] = json.dumps({'text': '面试 建场 assistant-b'})
        await self.handler.handle(self.channel, raw)
        self.assertIn('内容不一致', self.channel.send_interview_notice.await_args.args[1])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 1)

    async def test_old_end_message_never_ends_a_new_scene(self):
        sid = await self.create()
        end = self.raw(f'面试 结束 {sid}')
        await self.handler.handle(self.channel, end)
        new = await self.create()
        await self.handler.handle(self.channel, end)
        self.assertEqual(self.latest()['session_id'], new)
        self.assertEqual(self.latest()['state'], 'PENDING_BIND')

    async def test_unregistered_and_cross_device_do_not_create(self):
        self.assertIn('尚未获得', await self.send('面试 建场 assistant-a', sender_open_id='ou_stranger'))
        self.assertIn('无权', await self.send('面试 建场 unauthorized-device'))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 0)

    async def test_other_examiner_cannot_end_own_scene(self):
        sid = await self.create()
        other = self.registry._by_id['examiner-b']
        self.enroll(other)
        self.assertIn('无权', await self.send(f'面试 结束 {sid}', sender_open_id=other.examiner_ref))
        self.assertEqual(self.latest()['state'], 'PENDING_BIND')

    async def test_revocation_blocks_writes_but_end_cleans_up(self):
        sid = await self.create()
        await self.send(f'面试 设时 {sid} 1')
        self.roster.revoke('cli_a', self.examiner.examiner_ref)
        self.assertIn('已撤销', await self.send(f'面试 开始 {sid}'))
        self.assertIn('操作完成', await self.send(f'面试 结束 {sid}'))
        self.assertEqual(self.latest()['state'], 'ENDED')

    async def test_binding_code_redeemed_only_by_sdk_identity_without_granting_management(self):
        code = self.roster.issue_code('cli_a')
        self.assertIn('绑定成功', await self.send('面试 绑定 ' + code, sender_open_id='ou_new_examiner'))
        self.assertIn('尚未获得', await self.send('面试 建场 assistant-a', sender_open_id='ou_new_examiner'))
        self.assertIn('已使用', await self.send('面试 绑定 ' + code, sender_open_id='ou_attacker'))
        self.assertEqual({r['open_id'] for r in self.roster.list_examiners()},
                         {self.examiner.examiner_ref, 'ou_new_examiner'})
        with self.store._transaction() as db:
            self.assertNotIn(code, str([tuple(r) for r in db.execute('SELECT * FROM interview_binding_codes')]))

    async def test_invalid_expired_and_wrong_app_binding_code(self):
        code = self.roster.issue_code('cli_other')
        self.assertIn('不属于', await self.send('面试 绑定 ' + code))
        code = self.roster.issue_code('cli_a')
        self.now += 901
        self.assertIn('过期', await self.send('面试 绑定 ' + code))

    async def test_non_commands_fall_through_and_bad_syntax_is_consumed(self):
        for text in ['你好', '帮我开始面试', '面试题怎么做']:
            self.assertFalse(await self.handler.handle(self.channel, self.raw(text)))
        for text in ['面试 开始', '面试 开始 最近场次', '面试 设时 ' + 'a'*32 + ' 1.5', '面试 建场 assistant-a examiner-b']:
            self.assertIn('无法识别', await self.send(text))
        self.assertIn('管理指令', await self.send('面试 帮助'))
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 0)

    async def test_untrusted_metadata_is_consumed_without_reply_or_mutation(self):
        for changes in [{'app_id': 'cli_other'}, {'tenant_id': 'other'}, {'sender_type': 'bot'},
                        {'chat_type': 'group'}, {'sender_tenant': ''}, {'sender_open_id': ''},
                        {'create_time': 'nan'}, {'create_time': '0'}, {'create_time': '2000000'},
                        {'event_type': 'other'}, {'message_id': ''}]:
            self.assertTrue(await self.handler.handle(self.channel, self.raw('面试 建场 assistant-a', **changes)))
        self.channel.send_interview_notice.assert_not_awaited()
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 0)

    async def test_channel_config_change_cannot_retarget_commands(self):
        for config in [{'app_id': 'cli_other'}, {'app_id': 'cli_a', 'domain': 'https://example.invalid'}]:
            self.channel.config = config
            self.assertTrue(await self.handler.handle(self.channel, self.raw('面试 建场 assistant-a')))
        self.channel.send_interview_notice.assert_not_awaited()
        self.channel.channel_id = 'not-routed'
        self.assertFalse(await self.handler.handle(self.channel, self.raw('面试 建场 assistant-a')))

    async def test_reply_failure_does_not_rerun_command_or_fall_through(self):
        self.channel.send_interview_notice.side_effect = TimeoutError('synthetic-sensitive-error')
        raw = self.raw('面试 建场 assistant-a')
        self.assertTrue(await self.handler.handle(self.channel, raw))
        self.assertTrue(await self.handler.handle(self.channel, raw))
        self.assertEqual(self.handler.failures, 2)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 1)

    async def test_storage_failure_is_consumed(self):
        with patch.object(self.handler, '_execute', side_effect=RuntimeError('synthetic-sensitive-error')):
            self.assertTrue(await self.handler.handle(self.channel, self.raw('面试 建场 assistant-a')))
        self.assertEqual(self.handler.failures, 1)
        self.channel.send_interview_notice.assert_not_awaited()

    async def test_overload_closed_and_long_messages_are_consumed(self):
        self.handler.max_pending = 0
        self.assertTrue(await self.handler.handle(self.channel, self.raw('面试 建场 assistant-a')))
        self.handler.max_pending = 32
        self.assertTrue(await self.handler.handle(self.channel, self.raw('面试 ' + 'x'*600)))
        await self.handler.stop()
        self.assertTrue(await self.handler.handle(self.channel, self.raw('面试 建场 assistant-a')))
        self.channel.send_interview_notice.assert_not_awaited()

    async def test_stop_drains_inflight_reply(self):
        entered = asyncio.Event()
        release = asyncio.Event()
        async def wait(*args, **kwargs):
            entered.set()
            await release.wait()
        self.channel.send_interview_notice.side_effect = wait
        task = asyncio.create_task(self.handler.handle(self.channel, self.raw('面试 建场 assistant-a')))
        await entered.wait()
        stopping = asyncio.create_task(self.handler.stop())
        await asyncio.sleep(0)
        self.assertFalse(stopping.done())
        release.set()
        await asyncio.gather(task, stopping)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 1)

    async def test_issue_only_cli_needs_no_secret_or_sdk_connection_and_honors_ttl(self):
        script = Path(__file__).resolve().parents[1] / 'tools/live_interview_roster.py'
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / 'roster.db'
            result = await asyncio.to_thread(subprocess.run, [sys.executable, str(script), '--app-id', 'cli_fixture',
                '--roster-db', str(db_path), '--issue-only', '--code-ttl', '120'],
                stdin=subprocess.DEVNULL, text=True, capture_output=True, timeout=10, cwd=directory)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertRegex(result.stdout, r'面试 绑定 [A-Za-z0-9_-]+')
            self.assertNotIn('App Secret', result.stderr)
            self.assertEqual(db_path.stat().st_mode & 0o077, 0)
            with closing(sqlite3.connect(db_path)) as db:
                self.assertEqual(db.execute('SELECT expires_at-created_at FROM interview_binding_codes').fetchone()[0], 120)

    async def test_actual_sdk_callback_and_channel_factory_in_isolated_process(self):
        script = Path(__file__).resolve().parents[1] / 'tools/check_interview_feishu_commands_channel.py'
        result = await asyncio.to_thread(subprocess.run, [sys.executable, '-W', 'error::ResourceWarning', str(script)],
                                         text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('PASS: actual SDK callback', result.stdout)
        self.assertNotIn('ResourceWarning', result.stderr)

    async def test_factory_defaults_off_and_validates_routes(self):
        self.assertIsNone(from_config(None, None, channel_configs=[]))
        channels = [dict(id='channel-a', platform='feishu', enabled=True, config={'app_id': 'cli_a'})]
        good = dict(enabled=True, routes=[self.route])
        handler = from_config(good, self.service, channel_configs=channels)
        await handler.stop()
        for settings in [dict(enabled='true'), dict(enabled=True, routes=[]),
                         dict(good, routes=[self.route, self.route]), dict(good, secret='forbidden')]:
            with self.assertRaises(ValueError):
                from_config(settings, self.service, channel_configs=channels)
        for configs in [[], [dict(channels[0], enabled=False)],
                        [dict(channels[0], config={'app_id': 'cli_other'})]]:
            with self.assertRaises(ValueError):
                from_config(good, self.service, channel_configs=configs)
        with self.assertRaises(ValueError):
            from_config(good, None, channel_configs=channels)
