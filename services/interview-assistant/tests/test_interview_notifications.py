"""Outbox behavior with synthetic identities, fake time and an async fake sender."""

import asyncio
import concurrent.futures
from contextlib import closing
import pathlib
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))
from r1_interview.interview_notifications import Accepted, InterviewContext, NotAccepted, NotificationService
from r1_interview.interview_session import Examiner, SessionError, SessionStore


class FakeAdapter:
    def __init__(self, outcome=None):
        self.calls = []
        self.outcome = outcome if outcome is not None else Accepted('synthetic-message')

    async def send(self, delivery):
        self.calls.append(delivery)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


class InterviewNotifications(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = pathlib.Path(temp.name) / 'sessions.db'
        self.now = 1000.0
        self.sessions = SessionStore(self.path, clock=lambda: self.now)
        self.actor = Examiner('tenant-a', 'examiner-a', 'app-a')
        self.context = self.make_running('r1-a')
        self.service = NotificationService(self.sessions, cooldown_s=10, lease_s=5,
                                           retry_base_s=2, max_attempts=2)

    def make_running(self, device):
        session_id = self.sessions.create_pending(device, 'tenant-a')['session_id']
        self.sessions.bind_verified(session_id, self.actor)
        self.sessions.configure(session_id, self.actor, 60)
        self.sessions.start(session_id, self.actor)
        return InterviewContext(session_id, device, 'tenant-a')

    def submit(self, kind='HELP', request_id='request-a'):
        return self.service.submit(self.context, kind, request_id)

    def status(self, result):
        return self.service.status(self.context, result['notification_id'])['state']

    def deliver(self, adapter=None, claim=None):
        adapter = adapter if adapter is not None else FakeAdapter()
        claim = claim if claim is not None else self.service.claim()
        if claim is not None:
            asyncio.run(self.service.dispatch(claim, adapter))
        return adapter

    def row(self, result):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return dict(db.execute('SELECT * FROM interview_notifications WHERE notification_id=?',
                                   (result['notification_id'],)).fetchone())

    def test_success_uses_bound_recipient_and_fixed_template(self):
        result = self.submit()
        self.assertEqual(self.service.feedback(result), '已记录，正在联系考官。')
        adapter = self.deliver()
        delivery = adapter.calls[0]
        self.assertEqual((delivery.tenant_id, delivery.app_id, delivery.examiner_ref),
                         ('tenant-a', 'app-a', 'examiner-a'))
        self.assertIn('考生请求帮助', delivery.text)
        self.assertIn('r1-a', delivery.text)
        self.assertIn(self.context.session_id[:8], delivery.text)
        self.assertEqual(self.row(result)['message_id'], 'synthetic-message')
        public = self.service.status(self.context, result['notification_id'])
        self.assertEqual(set(public), {'notification_id', 'kind', 'state'})
        self.assertEqual(self.service.feedback(public), '通知已发送。')

    def test_review_continues_timer_and_has_distinct_message(self):
        before = self.sessions.status(self.context.session_id)
        result = self.submit('REVIEW')
        adapter = self.deliver()
        after = self.sessions.status(self.context.session_id)
        self.assertIn('考生申请验收', adapter.calls[0].text)
        self.assertEqual((after['state'], after['deadline_at']), ('RUNNING', before['deadline_at']))
        self.assertEqual(self.status(result), 'SENT')

    def test_same_request_and_nearby_voice_share_notification(self):
        first = self.submit()
        self.assertEqual(self.submit(), first)
        self.assertEqual(self.submit(request_id='voice-b'), first)
        self.deliver()
        self.now += 10
        self.assertNotEqual(self.submit(request_id='voice-c')['notification_id'], first['notification_id'])
        self.assertEqual(self.submit(request_id='voice-b')['notification_id'], first['notification_id'])

    def test_help_and_review_have_separate_cooldowns(self):
        self.assertNotEqual(self.submit()['notification_id'], self.submit('REVIEW')['notification_id'])

    def test_concurrent_repeated_voice_is_atomically_coalesced(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda i: self.submit(request_id=f'voice-{i}'), range(8)))
        self.assertEqual(len({r['notification_id'] for r in results}), 1)

    def test_invalid_actions_and_empty_request_id_are_rejected(self):
        for kind, request_id in [('GROUP_SEND', 'r'), ('HELP', ''), ('HELP', ' '), ('HELP', 'x' * 129)]:
            with self.subTest(kind=kind), self.assertRaises(SessionError):
                self.service.submit(self.context, kind, request_id)

    def test_cross_device_and_tenant_context_rejected(self):
        for context in [InterviewContext(self.context.session_id, 'other-device', 'tenant-a'),
                        InterviewContext(self.context.session_id, 'r1-a', 'other-tenant')]:
            with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
                self.service.submit(context, 'HELP', 'r')

    def test_two_devices_resolve_their_own_examiner(self):
        first = self.submit()
        second_id = self.sessions.create_pending('r1-b', 'tenant-a')['session_id']
        second_actor = Examiner('tenant-a', 'examiner-b', 'app-b')
        self.sessions.bind_verified(second_id, second_actor)
        self.sessions.configure(second_id, second_actor, 60)
        self.sessions.start(second_id, second_actor)
        second_context = InterviewContext(second_id, 'r1-b', 'tenant-a')
        second = self.service.submit(second_context, 'HELP', 'request-a')
        adapter = FakeAdapter()
        self.deliver(adapter)
        self.deliver(adapter)
        recipients = {call.notification_id: (call.examiner_ref, call.app_id) for call in adapter.calls}
        self.assertEqual(recipients[first['notification_id']], ('examiner-a', 'app-a'))
        self.assertEqual(recipients[second['notification_id']], ('examiner-b', 'app-b'))

    def test_status_cannot_read_another_session_notification(self):
        result = self.submit()
        other = self.make_running('r1-b')
        with self.assertRaisesRegex(SessionError, 'NO_NOTIFICATION'):
            self.service.status(other, result['notification_id'])

    def test_missing_app_binding_is_rejected(self):
        session_id = self.sessions.create_pending('legacy-r1', 'tenant-a')['session_id']
        actor = Examiner('tenant-a', 'legacy-examiner')
        self.sessions.bind_verified(session_id, actor)
        self.sessions.configure(session_id, actor, 60)
        self.sessions.start(session_id, actor)
        with self.assertRaisesRegex(SessionError, 'NO_BINDING'):
            self.service.submit(InterviewContext(session_id, 'legacy-r1', 'tenant-a'), 'HELP', 'r')

    def test_end_cancels_pending_and_idempotent_request_returns_original(self):
        result = self.submit()
        self.sessions.end(self.context.session_id, self.actor)
        self.assertEqual(self.status(result), 'CANCELLED')
        self.assertEqual(self.submit()['notification_id'], result['notification_id'])
        with self.assertRaisesRegex(SessionError, 'NOT_RUNNING'):
            self.submit(request_id='new-request')
        self.assertIsNone(self.service.claim())

    def test_end_after_claim_before_dispatch_cancels_send(self):
        result = self.submit()
        claim = self.service.claim()
        self.sessions.end(self.context.session_id, self.actor)
        adapter = self.deliver(claim=claim)
        self.assertEqual(adapter.calls, [])
        self.assertEqual(self.status(result), 'CANCELLED')

    def test_at_deadline_new_request_rejected_and_expiration_persisted(self):
        result = self.submit()
        self.now += 60
        with self.assertRaisesRegex(SessionError, 'NOT_RUNNING'):
            self.submit(request_id='after-deadline')
        self.assertEqual(self.sessions.status(self.context.session_id)['state'], 'EXPIRED')
        self.assertEqual(self.row(result)['state'], 'CANCELLED')

    def test_claim_checks_deadline_without_an_active_dialogue(self):
        result = self.submit()
        self.now += 60
        self.assertIsNone(self.service.claim())
        self.assertEqual(self.row(result)['state'], 'CANCELLED')

    def test_definite_rejection_fails_without_retry(self):
        result = self.submit()
        self.deliver(FakeAdapter(NotAccepted()))
        self.assertEqual(self.status(result), 'FAILED')
        self.assertIsNone(self.service.claim())

    def test_explicit_nonacceptance_retries_with_backoff_and_limit(self):
        result = self.submit()
        adapter = FakeAdapter(NotAccepted(retryable=True))
        self.deliver(adapter)
        self.assertEqual(self.status(result), 'QUEUED')
        self.assertIsNone(self.service.claim())
        self.now += 2
        self.deliver(adapter)
        self.assertEqual(self.status(result), 'FAILED')
        self.assertEqual(len(adapter.calls), 2)

    def test_timeout_or_unknown_error_is_not_retried(self):
        for kind, outcome in [('HELP', TimeoutError()), ('REVIEW', RuntimeError('private-vendor-detail'))]:
            result = self.submit(kind)
            self.deliver(FakeAdapter(outcome))
            self.assertEqual(self.status(result), 'UNKNOWN')
            self.assertNotIn('private-vendor-detail', self.service.feedback(
                self.service.status(self.context, result['notification_id'])))
        self.now += 6
        self.assertIsNone(self.service.claim())

    def test_missing_platform_receipt_is_unknown(self):
        result = self.submit()
        self.deliver(FakeAdapter(Accepted('')))
        self.assertEqual(self.status(result), 'UNKNOWN')

    def test_cancelled_worker_preserves_unknown_and_propagates_cancellation(self):
        result = self.submit()
        with self.assertRaises(asyncio.CancelledError):
            self.deliver(FakeAdapter(asyncio.CancelledError()))
        self.assertEqual(self.status(result), 'UNKNOWN')
        self.assertIsNone(self.service.claim())

    def test_restart_recovers_lease_before_send_without_duplicate(self):
        result = self.submit()
        old_claim = self.service.claim()
        self.now += 5
        restarted = NotificationService(SessionStore(self.path, clock=lambda: self.now))
        new_claim = restarted.claim()
        stale_adapter = self.deliver(claim=old_claim)
        self.assertEqual(stale_adapter.calls, [])
        adapter = FakeAdapter()
        asyncio.run(restarted.dispatch(new_claim, adapter))
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(self.status(result), 'SENT')

    def test_crash_after_dispatch_marker_becomes_unknown(self):
        class ProcessDied(BaseException):
            pass
        result = self.submit()
        adapter = FakeAdapter(ProcessDied())
        with self.assertRaises(ProcessDied):
            self.deliver(adapter)
        self.now += 5
        self.assertIsNone(self.service.claim())
        self.assertEqual(self.status(result), 'UNKNOWN')
        self.assertEqual(len(adapter.calls), 1)

    def test_late_acceptance_after_end_is_still_recorded(self):
        service = self
        class EndDuringSend:
            async def send(self, delivery):
                service.sessions.end(service.context.session_id, service.actor)
                return Accepted('late-message')
        result = self.submit()
        self.deliver(EndDuringSend())
        self.assertEqual(self.status(result), 'SENT')
        self.assertEqual(self.sessions.status(self.context.session_id)['state'], 'ENDED')

    def test_late_acceptance_can_resolve_unknown_expired_lease(self):
        service = self
        class SlowSender:
            async def send(self, delivery):
                service.now += 5
                self_claim = service.service.claim()
                assert self_claim is None
                return Accepted('late-message')
        result = self.submit()
        self.deliver(SlowSender())
        self.assertEqual(self.status(result), 'SENT')

    def test_explicit_rejection_after_end_does_not_retry(self):
        service = self
        class EndAndReject:
            async def send(self, delivery):
                service.sessions.end(service.context.session_id, service.actor)
                raise NotAccepted(retryable=True)
        result = self.submit()
        self.deliver(EndAndReject())
        self.assertEqual(self.status(result), 'CANCELLED')

    def test_same_claim_cannot_send_twice(self):
        result = self.submit()
        claim = self.service.claim()
        adapter = self.deliver(claim=claim)
        self.deliver(adapter, claim)
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(self.status(result), 'SENT')

    def test_two_workers_cannot_claim_one_notification(self):
        self.submit()
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            claims = list(pool.map(lambda _: self.service.claim(), range(8)))
        self.assertEqual(sum(claim is not None for claim in claims), 1)

    def test_request_and_outbox_roll_back_together(self):
        with patch.object(self.service, '_public', side_effect=RuntimeError('storage-fault')):
            with self.assertRaisesRegex(RuntimeError, 'storage-fault'):
                self.submit()
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM interview_notifications').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT count(*) FROM interview_notification_requests').fetchone()[0], 0)
        self.assertEqual(self.submit()['state'], 'QUEUED')

    def test_new_session_does_not_deliver_old_session_queue(self):
        old = self.submit()
        self.sessions.end(self.context.session_id, self.actor)
        self.context = self.make_running('r1-a')
        new = self.submit()
        adapter = self.deliver()
        self.assertEqual(len(adapter.calls), 1)
        self.assertEqual(adapter.calls[0].notification_id, new['notification_id'])
        self.assertEqual(self.row(old)['state'], 'CANCELLED')


if __name__ == '__main__':
    unittest.main()
