"""Synthetic authenticated envelopes only; this is NOT a Feishu signature format."""

import concurrent.futures
from contextlib import closing
import hashlib
import hmac
import json
import pathlib
import sqlite3
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))
from interview_binding import BindingEvent, BindingService
from interview_session import Examiner, SessionError, SessionStore


TEST_KEY = b'offline-test-key-never-use-as-deployment-config'


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':')).encode()


def verify_synthetic(envelope):
    parsed = json.loads(envelope)
    signature = hmac.new(TEST_KEY, canonical(parsed['event']), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, parsed['signature']):
        raise ValueError('invalid signature')
    return BindingEvent(**parsed['event'])


class InterviewBindings(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = pathlib.Path(temp.name) / 'sessions.db'
        self.now = 1000.0
        self.store = SessionStore(self.path, clock=lambda: self.now)
        self.service = BindingService(self.store, tenant_id='tenant-a', app_id='app-a',
                                      examiners=frozenset({'examiner-a', 'examiner-b'}),
                                      verifier=verify_synthetic, max_attempts=2)
        self.session = self.store.create_pending('r1-a', 'tenant-a')['session_id']
        self.challenge = self.service.issue(self.session, 'r1-a')

    def envelope(self, **overrides):
        event = dict(tenant_id='tenant-a', app_id='app-a', event_id=uuid.uuid4().hex,
                     examiner_ref='examiner-a', occurred_at=self.now,
                     session_id=self.session, device_id='r1-a',
                     challenge_id=self.challenge['challenge_id'], token=self.challenge['token'])
        event.update(overrides)
        return canonical({'event': event,
                          'signature': hmac.new(TEST_KEY, canonical(event), hashlib.sha256).hexdigest()})

    def challenge_row(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            return dict(db.execute('SELECT * FROM interview_binding_challenges WHERE challenge_id=?',
                                   (self.challenge['challenge_id'],)).fetchone())

    def test_valid_binding_requires_configuration_before_start(self):
        row = self.service.redeem(self.envelope())
        self.assertEqual((row['examiner_ref'], row['examiner_app_id']), ('examiner-a', 'app-a'))
        self.assertEqual(row['state'], 'PENDING_BIND')
        actor = Examiner('tenant-a', 'examiner-a', 'app-a')
        self.store.configure(self.session, actor, 60)
        self.assertEqual(self.store.start(self.session, actor)['state'], 'RUNNING')

    def test_invalid_signature_does_not_bind_or_use_attempt(self):
        data = json.loads(self.envelope())
        data['event']['examiner_ref'] = 'examiner-b'
        with self.assertRaisesRegex(SessionError, 'INVALID_EVENT'):
            self.service.redeem(canonical(data))
        self.assertEqual(self.challenge_row()['attempts'], 0)
        self.assertIsNone(self.store.status(self.session)['examiner_ref'])

    def test_wrong_scope_and_unauthorized_examiner_rejected(self):
        for fields in [{'tenant_id': 'other'}, {'app_id': 'other'}, {'examiner_ref': 'candidate'}]:
            with self.subTest(fields=fields), self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
                self.service.redeem(self.envelope(**fields))
        self.assertEqual(self.challenge_row()['attempts'], 0)

    def test_session_and_device_cannot_be_substituted(self):
        for fields in [{'device_id': 'r1-b'}, {'session_id': 'another-session'}]:
            with self.subTest(fields=fields), self.assertRaisesRegex(SessionError, 'CONTEXT_MISMATCH'):
                self.service.redeem(self.envelope(**fields))
        self.assertIsNone(self.store.status(self.session)['examiner_ref'])

    def test_challenge_expiration_includes_exact_boundary(self):
        self.now = self.challenge['expires_at']
        with self.assertRaisesRegex(SessionError, 'CHALLENGE_EXPIRED'):
            self.service.redeem(self.envelope())

    def test_stale_future_and_nonfinite_event_time_rejected(self):
        for timestamp, error in [(699, 'STALE_EVENT'), (1031, 'STALE_EVENT'),
                                 (float('nan'), 'INVALID_EVENT'), (True, 'INVALID_EVENT')]:
            with self.subTest(timestamp=timestamp), self.assertRaisesRegex(SessionError, error):
                self.service.redeem(self.envelope(occurred_at=timestamp))

    def test_event_replay_survives_restart(self):
        envelope = self.envelope()
        self.service.redeem(envelope)
        restarted = BindingService(SessionStore(self.path, clock=lambda: self.now),
                                   tenant_id='tenant-a', app_id='app-a',
                                   examiners=frozenset({'examiner-a'}), verifier=verify_synthetic)
        with self.assertRaisesRegex(SessionError, 'REPLAY'):
            restarted.redeem(envelope)

    def test_consumed_challenge_cannot_bind_another_examiner(self):
        self.service.redeem(self.envelope())
        with self.assertRaisesRegex(SessionError, 'CHALLENGE_USED'):
            self.service.redeem(self.envelope(examiner_ref='examiner-b'))
        self.assertEqual(self.store.status(self.session)['examiner_ref'], 'examiner-a')

    def test_wrong_tokens_lock_and_failure_records_commit(self):
        for attempt in range(2):
            envelope = self.envelope(token='wrong-token')
            with self.assertRaisesRegex(SessionError, 'INVALID_CHALLENGE'):
                self.service.redeem(envelope)
            with self.assertRaisesRegex(SessionError, 'REPLAY'):
                self.service.redeem(envelope)
            self.assertEqual(self.challenge_row()['attempts'], attempt + 1)
        with self.assertRaisesRegex(SessionError, 'CHALLENGE_LOCKED'):
            self.service.redeem(self.envelope())

    def test_reissuing_revokes_previous_challenge(self):
        old = self.envelope()
        replacement = self.service.issue(self.session, 'r1-a')
        with self.assertRaisesRegex(SessionError, 'CHALLENGE_USED'):
            self.service.redeem(old)
        self.challenge = replacement
        self.service.redeem(self.envelope())

    def test_issue_checks_scope_and_refuses_bound_session(self):
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.service.issue(self.session, 'r1-b')
        self.service.redeem(self.envelope())
        with self.assertRaisesRegex(SessionError, 'CONFLICT'):
            self.service.issue(self.session, 'r1-a')

    def test_app_scoped_identity_cannot_be_reused_from_another_app(self):
        self.service.redeem(self.envelope())
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.store.configure(self.session, Examiner('tenant-a', 'examiner-a', 'app-b'), 60)

    def test_only_token_digest_persisted(self):
        self.service.redeem(self.envelope())
        self.assertEqual(self.challenge_row()['token_digest'],
                         hashlib.sha256(self.challenge['token'].encode()).hexdigest())
        self.assertNotIn(self.challenge['token'].encode(), self.path.read_bytes())

    def test_concurrent_redemptions_bind_exactly_one_examiner(self):
        envelopes = [self.envelope(examiner_ref='examiner-a' if i % 2 else 'examiner-b')
                     for i in range(8)]
        def redeem(envelope):
            try:
                return self.service.redeem(envelope)['examiner_ref']
            except SessionError as exc:
                return str(exc)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(redeem, envelopes))
        self.assertEqual(outcomes.count('CHALLENGE_USED'), 7)
        self.assertEqual(sum(o in ('examiner-a', 'examiner-b') for o in outcomes), 1)

    def test_storage_failure_rolls_back_binding_challenge_and_event(self):
        envelope = self.envelope()
        with patch.object(self.store, '_event', side_effect=RuntimeError('simulated storage failure')):
            with self.assertRaisesRegex(RuntimeError, 'simulated storage failure'):
                self.service.redeem(envelope)
        self.assertIsNone(self.challenge_row()['consumed_at'])
        self.assertIsNone(self.store.status(self.session)['examiner_ref'])
        self.service.redeem(envelope)

    def test_malformed_envelopes_fail_closed(self):
        for envelope in [b'', b'{}', b'not-json', b'x' * 65537, {'verified': True}]:
            with self.subTest(envelope_type=type(envelope)), self.assertRaisesRegex(SessionError, 'INVALID_EVENT'):
                self.service.redeem(envelope)

    def test_old_database_migration_preserves_existing_session(self):
        old_path = self.path.with_name('legacy.db')
        with closing(sqlite3.connect(old_path)) as db, db:
            db.execute('''CREATE TABLE interview_sessions (
                session_id TEXT PRIMARY KEY, device_id TEXT, tenant_id TEXT,
                examiner_ref TEXT, duration_s INTEGER, state TEXT,
                started_at REAL, deadline_at REAL, ended_at REAL, version INTEGER)''')
            db.execute("INSERT INTO interview_sessions VALUES ('old','r1-old','tenant-a','legacy',60,'RUNNING',1000,1060,NULL,3)")
        upgraded = SessionStore(old_path, clock=lambda: self.now)
        row = upgraded.status('old')
        self.assertEqual((row['examiner_app_id'], row['deadline_at'], row['remaining_s']), ('', 1060, 60))


if __name__ == '__main__':
    unittest.main()
