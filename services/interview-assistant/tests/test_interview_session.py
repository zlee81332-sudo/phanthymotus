"""Offline state and restart tests. No imports of the live runtime or drivers."""

import concurrent.futures
from contextlib import closing
import pathlib
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))
from r1_interview.interview_session import Examiner, SessionError, SessionStore


class InterviewSessions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = pathlib.Path(temp.name) / 'sessions.db'
        self.now = 1000.0
        self.store = SessionStore(self.path, clock=lambda: self.now)
        self.actor = Examiner('tenant-a', 'examiner-a')
        self.session = self.store.create_pending('r1-a', 'tenant-a')['session_id']

    def ready(self, duration=60):
        self.store.bind_verified(self.session, self.actor)
        return self.store.configure(self.session, self.actor, duration)

    def running(self):
        self.ready()
        return self.store.start(self.session, self.actor)

    def count_event(self, kind):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT count(*) FROM interview_events WHERE event_type=?',
                              (kind,)).fetchone()[0]

    def test_start_requires_binding_and_configuration(self):
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.store.start(self.session, self.actor)
        self.store.bind_verified(self.session, self.actor)
        with self.assertRaisesRegex(SessionError, 'CONFLICT'):
            self.store.start(self.session, self.actor)

    def test_empty_identity_cannot_configure_unbound_session(self):
        for empty_ref in ['', None]:
            with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
                self.store.configure(self.session, Examiner('tenant-a', empty_ref), 60)

    def test_wrong_tenant_and_examiner_cannot_manage(self):
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.store.bind_verified(self.session, Examiner('tenant-b', 'examiner-a'))
        self.ready()
        for actor in [Examiner('tenant-b', 'examiner-a'), Examiner('tenant-a', 'other')]:
            with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
                self.store.start(self.session, actor)

    def test_duration_bounds_and_boolean_rejected(self):
        self.ready()
        for duration in [True, 0, -1, 1.5, '60', 86401]:
            with self.subTest(duration=duration), self.assertRaisesRegex(SessionError, 'INVALID_DURATION'):
                self.store.configure(self.session, self.actor, duration)

    def test_repeated_start_preserves_deadline(self):
        first = self.running()
        self.now += 20
        self.assertEqual(self.store.start(self.session, self.actor), first)
        self.assertEqual(self.count_event('STARTED'), 1)

    def test_remaining_uses_ceiling_and_exact_boundary_expires(self):
        self.running()
        self.now = 1059.9
        self.assertEqual(self.store.status(self.session)['remaining_s'], 1)
        self.now = 1060
        status = self.store.status(self.session)
        self.assertEqual((status['state'], status['remaining_s']), ('EXPIRED', 0))

    def test_restart_preserves_deadline_and_recovers_once(self):
        first = self.running()
        restarted = SessionStore(self.path, clock=lambda: self.now)
        self.now += 30
        self.assertEqual(restarted.recover()[0]['deadline_at'], first['deadline_at'])
        self.now += 40
        self.assertEqual(restarted.recover(), [])
        restarted.recover()
        self.assertEqual(self.count_event('EXPIRED'), 1)

    def test_old_or_early_callback_has_no_effect(self):
        run = self.running()
        self.assertEqual(self.store.expire(self.session, run['version'])['state'], 'RUNNING')
        self.now += 60
        self.assertEqual(self.store.expire(self.session, run['version'] - 1)['state'], 'RUNNING')
        self.assertEqual(self.store.expire(self.session, run['version'])['state'], 'EXPIRED')
        self.store.expire(self.session, run['version'])
        self.assertEqual(self.count_event('EXPIRED'), 1)

    def test_end_at_deadline_is_expiration(self):
        self.running()
        self.now += 60
        self.assertEqual(self.store.end(self.session, self.actor)['state'], 'EXPIRED')
        self.assertEqual(self.count_event('ENDED'), 0)

    def test_early_end_blocks_old_callbacks(self):
        run = self.running()
        self.now += 1
        self.store.end(self.session, self.actor)
        self.now += 100
        self.assertEqual(self.store.expire(self.session, run['version'])['state'], 'ENDED')
        self.assertEqual(self.count_event('EXPIRED'), 0)

    def test_device_uniqueness_and_independent_devices(self):
        with self.assertRaisesRegex(SessionError, 'CONFLICT'):
            self.store.create_pending('r1-a', 'tenant-a')
        other = self.store.create_pending('r1-b', 'tenant-a')
        self.assertNotEqual(other['session_id'], self.session)

    def test_old_session_cannot_affect_new_run(self):
        old = self.running()
        self.now += 61
        new = self.store.create_pending('r1-a', 'tenant-a')
        self.store.expire(self.session, old['version'])
        self.assertEqual(self.store.status(new['session_id'])['state'], 'PENDING_BIND')

    def test_bound_examiner_cannot_be_replaced(self):
        self.ready()
        with self.assertRaisesRegex(SessionError, 'CONFLICT'):
            self.store.bind_verified(self.session, Examiner('tenant-a', 'other'))

    def test_concurrent_start_creates_one_event(self):
        self.ready()
        def start(_):
            return SessionStore(self.path, clock=lambda: self.now).start(self.session, self.actor)
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(start, range(8)))
        self.assertEqual({r['deadline_at'] for r in rows}, {1060.0})
        self.assertEqual(self.count_event('STARTED'), 1)

    def test_concurrent_end_and_expire_at_boundary(self):
        run = self.running()
        self.now += 60
        def act(i):
            store = SessionStore(self.path, clock=lambda: self.now)
            return (store.end(self.session, self.actor) if i % 2
                    else store.expire(self.session, run['version']))
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            rows = list(pool.map(act, range(8)))
        self.assertEqual({r['state'] for r in rows}, {'EXPIRED'})
        self.assertEqual(self.count_event('EXPIRED'), 1)
        self.assertEqual(self.count_event('ENDED'), 0)


if __name__ == '__main__':
    unittest.main()
