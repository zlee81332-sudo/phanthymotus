"""Fixed-scope MCP gateway and internal input capability tests, no live data."""
import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from r1_interview.gateway import CandidateGateway
from r1_interview.interview_session import Examiner, SessionError, SessionStore
from r1_interview.interview_notifications import Accepted
from r1_interview.turns import Scope, TurnAuthority, VerifiedInput


class Gateway(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.now = 1000.0
        self.store = SessionStore(Path(directory.name) / 'state.db', clock=lambda: self.now)
        self.scope = Scope('assistant-b', 'owner-tenant', 'cli_test', '/trusted/asr')
        self.actor = Examiner('owner-tenant', 'ou_test_examiner', 'cli_test')
        self.sid = self.create_scene()
        self.gateway = CandidateGateway(self.store, self.scope, offline_queue=True)
        self.event = VerifiedInput('/trusted/asr', 'synthetic-event', self.now)
        self.token = self.gateway.authority.issue(self.event)

    def create_scene(self):
        sid = self.store.create_pending('assistant-b', 'owner-tenant', 'cli_test')['session_id']
        self.store.bind_verified(sid, self.actor)
        self.store.configure(sid, self.actor, 300)
        self.store.start(sid, self.actor)
        return sid

    async def call(self, action, **args):
        return await self.gateway.call({'action': action, 'turn_token': self.token, **args})

    def scalar(self, query):
        with closing(sqlite3.connect(self.store.path)) as db:
            return db.execute(query).fetchone()[0]

    async def test_time_queue_and_simulated_delivery_use_fixed_examiner(self):
        self.now += 20
        self.assertEqual((await self.call('status'))['remaining_s'], 280)
        queued = await self.call('notify', kind='HELP')
        self.assertEqual(queued['state'], 'QUEUED')
        self.assertIn('离线测试', queued['message'])
        deliveries = []
        class Sender:
            async def send(_, delivery):
                deliveries.append(delivery)
                return Accepted('om_synthetic')
        await self.gateway.notifications.dispatch(self.gateway.notifications.claim(), Sender())
        self.assertEqual(deliveries[0].examiner_ref, 'ou_test_examiner')
        result = await self.call('notification_status')
        self.assertEqual(result['state'], 'SENT')
        self.assertIn('尚未连接真实发送', result['message'])

    async def test_default_refuses_notification_even_with_valid_input(self):
        gateway = CandidateGateway(self.store, self.scope)
        token = gateway.authority.issue(self.event)
        result = await gateway.call({'action': 'notify', 'turn_token': token, 'kind': 'HELP'})
        self.assertEqual(result['code'], 'NOTIFICATION_NOT_CONNECTED')
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_notifications'), 0)

    async def test_forged_missing_and_tampered_input_tokens_do_not_queue(self):
        for token in ['', 'made-up-token', 'x' + self.token[1:], self.token[:-1] + ('a' if self.token[-1] != 'a' else 'b')]:
            result = await self.gateway.call({'action': 'notify', 'turn_token': token, 'kind': 'HELP'})
            self.assertFalse(result['ok'])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_notifications'), 0)

    async def test_model_cannot_choose_identity_target_body_url_or_management(self):
        for extra in [{'session_id': self.sid}, {'device_id': 'other'}, {'examiner_ref': 'ou_other'},
                      {'text': 'untrusted'}, {'url': 'https://example.invalid'}, {'tenant_id': 'other'}]:
            result = await self.call('notify', kind='HELP', **extra)
            self.assertEqual(result['code'], 'INVALID_ARGUMENTS')
        for action in ['create', 'bind', 'start', 'end', 'config', 'issue_turn']:
            self.assertEqual((await self.call(action))['code'], 'TOOL_NOT_ALLOWED')
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_notifications'), 0)

    async def test_metadata_never_grants_authority_or_selects_device(self):
        result = await self.call('status', instance_id='untrusted-other-device', _trace_id='forged-admin')
        self.assertEqual(result['remaining_s'], 300)
        result = await self.gateway.call({'action': 'status', 'instance_id': 'assistant-b', '_trace_id': 'admin'})
        self.assertFalse(result['ok'])
        self.assertEqual((await self.call('status', _trace_id={'role': 'admin'}))['code'], 'INVALID_ARGUMENTS')

    async def test_repeat_event_does_not_extend_ttl_and_changed_time_conflicts(self):
        self.now += 10
        self.assertEqual(self.gateway.authority.issue(self.event), self.token)
        with self.assertRaisesRegex(SessionError, 'INPUT_CONFLICT'):
            self.gateway.authority.issue(VerifiedInput('/trusted/asr', self.event.event_id, self.now))
        self.now = 1090
        self.assertEqual((await self.call('notify', kind='HELP'))['code'], 'STALE_INPUT')

    async def test_duplicate_request_cannot_send_second_kind_after_cooldown(self):
        first = await self.call('notify', kind='HELP')
        self.now += 31
        same = await self.call('notify', kind='HELP')
        self.assertEqual(first['notification_id'], same['notification_id'])
        self.assertEqual((await self.call('notify', kind='REVIEW'))['code'], 'TURN_ALREADY_USED')
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_notifications'), 1)

    async def test_concurrent_kinds_choose_one_decision(self):
        results = await asyncio.gather(self.call('notify', kind='HELP'), self.call('notify', kind='REVIEW'))
        self.assertEqual(sum(r['ok'] for r in results), 1)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_notifications'), 1)

    async def test_old_event_and_capability_never_bind_to_next_scene(self):
        self.store.end(self.sid, self.actor)
        new = self.create_scene()
        self.assertNotEqual(new, self.sid)
        with self.assertRaisesRegex(SessionError, 'STALE_INPUT'):
            self.gateway.authority.issue(self.event)
        self.assertEqual((await self.call('notify', kind='HELP'))['code'], 'STALE_INPUT')
        fresh = self.gateway.authority.issue(VerifiedInput('/trusted/asr', 'fresh', self.now))
        result = await self.gateway.call({'action': 'status', 'turn_token': fresh})
        self.assertTrue(result['ok'])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_notifications'), 0)

    async def test_ready_scene_is_readable_but_cannot_notify_or_reuse_after_start(self):
        self.store.end(self.sid, self.actor)
        sid = self.store.create_pending('assistant-b', 'owner-tenant', 'cli_test')['session_id']
        self.store.bind_verified(sid, self.actor)
        self.store.configure(sid, self.actor, 300)
        token = self.gateway.authority.issue(VerifiedInput('/trusted/asr', 'before-start', self.now))
        result = await self.gateway.call({'action': 'status', 'turn_token': token})
        self.assertEqual(result['state'], 'READY')
        result = await self.gateway.call({'action': 'notify', 'turn_token': token, 'kind': 'HELP'})
        self.assertEqual(result['code'], 'NOT_RUNNING')
        self.store.start(sid, self.actor)
        result = await self.gateway.call({'action': 'notify', 'turn_token': token, 'kind': 'HELP'})
        self.assertEqual(result['code'], 'STALE_INPUT')

    async def test_new_input_after_deadline_queries_expired_and_cannot_notify(self):
        self.now += 300
        token = self.gateway.authority.issue(VerifiedInput('/trusted/asr', 'after-deadline', self.now))
        result = await self.gateway.call({'action': 'status', 'turn_token': token})
        self.assertEqual((result['state'], result['remaining_s']), ('EXPIRED', 0))
        result = await self.gateway.call({'action': 'notify', 'turn_token': token, 'kind': 'HELP'})
        self.assertEqual(result['code'], 'NOT_RUNNING')
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_notifications'), 0)

    async def test_wrong_source_old_future_or_nonfinite_input_refused(self):
        for source, timestamp in [('/other/asr', self.now), ('/trusted/asr', 960),
                                  ('/trusted/asr', 1006), ('/trusted/asr', float('nan')),
                                  ('/trusted/asr', True), ('/trusted/asr', 999)]:
            with self.assertRaises(SessionError):
                self.gateway.authority.issue(VerifiedInput(source, 'bad', timestamp))

    async def test_restart_invalidates_old_signature_and_preserves_event_binding(self):
        restarted = CandidateGateway(SessionStore(self.store.path, clock=lambda: self.now), self.scope, offline_queue=True)
        self.assertEqual((await restarted.call({'action': 'status', 'turn_token': self.token}))['code'], 'INVALID_TURN')
        fresh = restarted.authority.issue(self.event)
        self.assertTrue((await restarted.call({'action': 'status', 'turn_token': fresh}))['ok'])
        await self.call('notify', kind='HELP')
        result = await restarted.call({'action': 'notify', 'turn_token': fresh, 'kind': 'HELP'})
        self.assertTrue(result['ok'])
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_notifications'), 1)

    async def test_cross_scope_token_rejected_even_with_same_signing_key(self):
        authority = TurnAuthority(self.store, Scope('other-device', 'owner-tenant', 'cli_test', '/trusted/asr'))
        authority._key = self.gateway.authority._key
        with self.assertRaisesRegex(SessionError, 'STALE_INPUT'):
            authority.verify(self.token)

    async def test_failure_after_decision_can_retry_same_kind(self):
        with patch.object(self.gateway.notifications, 'submit', side_effect=sqlite3.OperationalError('synthetic-secret')):
            result = await self.call('notify', kind='HELP')
            self.assertFalse(result['ok'])
            self.assertNotIn('synthetic-secret', str(result))
        self.assertTrue((await self.call('notify', kind='HELP'))['ok'])
        self.assertEqual((await self.call('notify', kind='REVIEW'))['code'], 'TURN_ALREADY_USED')

    async def test_input_storage_contains_no_raw_event_id_or_capability(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            rows = db.execute('SELECT * FROM interview_input_bindings').fetchall()
        self.assertNotIn(self.event.event_id, str(rows))
        self.assertNotIn(self.token, str(rows))

    async def test_invalid_fixed_scope_and_ttl_refused(self):
        with self.assertRaises(ValueError):
            Scope('', 'tenant', 'app', 'source')
        for ttl in [True, 0, 91]:
            with self.assertRaises(ValueError):
                TurnAuthority(self.store, self.scope, ttl_s=ttl)
