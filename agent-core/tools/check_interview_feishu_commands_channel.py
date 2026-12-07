"""Real SDK callback/Channel factory wiring with fixtures; no SDK connection or HTTP."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import types
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
S = types.SimpleNamespace


def main():
    previous = Path.cwd()
    previous_db = os.environ.get('DB_PATH')
    with tempfile.TemporaryDirectory(prefix='interview-command-channel-') as directory:
        os.chdir(directory)
        os.environ['DB_PATH'] = str(Path(directory) / 'config.db')
        try:
            import config
            from channel.adapters.feishu import FeishuAdapter
            from channel.manager import ChannelManager
            from interview_management import ManagementService, OperatorRegistry
            from interview_session import SessionStore
            from interview_examiner_roster import ExaminerRoster
            from interview_feishu_commands import from_config

            async def exercise():
                path = Path(directory) / 'interview.db'
                principal = dict(principal_id='examiner', role='examiner', tenant_id='owner-tenant',
                                 app_id='cli_fixture', examiner_ref='ou_fixture', devices=['assistant-b'],
                                 token_sha256=hashlib.sha256(b'synthetic-test-token').hexdigest())
                service = ManagementService(SessionStore(path), OperatorRegistry([principal]), examiner_self_service=True)
                roster = ExaminerRoster(path)
                roster.redeem(roster.issue_code('cli_fixture'), 'cli_fixture', 'ou_fixture', 'external-tenant', True)
                ch_cfg = dict(id='fixture-channel', platform='feishu', enabled=True, config={'app_id': 'cli_fixture'})
                settings = dict(enabled=True, routes=[dict(channel_id='fixture-channel', tenant_id='owner-tenant', app_id='cli_fixture')])
                handler = from_config(settings, service, channel_configs=[ch_cfg])
                manager = ChannelManager()
                manager.interview_feishu_commands = handler
                with patch.object(FeishuAdapter, 'start', AsyncMock()), patch('channel.manager._update_status'):
                    await manager._start_adapter(ch_cfg, retries=1)
                adapter = manager.get_adapter('fixture-channel')
                assert adapter._interview_ingress.__self__ is manager
                adapter._loop = asyncio.get_running_loop()
                adapter.send_interview_notice = AsyncMock()
                adapter._on_message = AsyncMock()
                completed = asyncio.Event()
                process = adapter._process_event
                async def checked(raw):
                    try:
                        await process(raw)
                    finally:
                        completed.set()
                adapter._process_event = checked

                def event(text, mid='om_fixture_command', **header_fields):
                    header = dict(app_id='cli_fixture', tenant_key='owner-tenant', event_type='im.message.receive_v1')
                    header.update(header_fields)
                    return S(header=S(**header), event=S(
                        sender=S(sender_type='user', sender_id=S(open_id='ou_fixture'), tenant_key='external-tenant'),
                        message=S(message_id=mid, message_type='text', content=json.dumps({'text': text}),
                                  chat_type='p2p', chat_id='oc_fixture', create_time=str(int(time.time()*1000)), mentions=[])))

                async def receive(data):
                    completed.clear()
                    await asyncio.to_thread(adapter._handle_message_event, data)
                    await asyncio.wait_for(completed.wait(), 2)

                await receive(event('面试 建场 assistant-b'))
                scenes = service.list_sessions(service.registry._by_id['examiner'])
                assert len(scenes) == 1 and scenes[0]['examiner_bound']
                adapter._on_message.assert_not_awaited()
                adapter.send_interview_notice.assert_awaited_once()
                assert adapter.send_interview_notice.await_args.args[0] == 'ou_fixture'
                await receive(event('面试 建场 assistant-b'))
                assert len(service.list_sessions(service.registry._by_id['examiner'])) == 1
                await receive(event('面试 建场 assistant-b', 'om_invalid', app_id='cli_wrong'))
                assert adapter.send_interview_notice.await_count == 2
                adapter._on_message.assert_not_awaited()
                await receive(event('你好', 'om_ordinary'))
                adapter._on_message.assert_awaited_once()
                await handler.stop()
                await receive(event('面试 建场 assistant-b', 'om_after_close'))
                assert adapter._on_message.await_count == 1
                print('PASS: actual SDK callback → factory-installed Channel hook → management/SQLite; reserved commands never reach generic Agent; synthetic replies only')
            try:
                asyncio.run(exercise())
            finally:
                connection = getattr(config._conn_local, 'conn', None)
                if connection is not None:
                    connection.close()
        finally:
            os.chdir(previous)
            if previous_db is None:
                os.environ.pop('DB_PATH', None)
            else:
                os.environ['DB_PATH'] = previous_db


if __name__ == '__main__':
    main()
