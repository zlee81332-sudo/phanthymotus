"""Scoped operator commands, durable receipts and admin-confirmed list binding."""

import concurrent.futures
from contextlib import closing
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from r1_interview.interview_management import ManagementService, OperatorRegistry, check_dashboard_token, check_runtime_database, from_config
from r1_interview.interview_notifications import InterviewContext, NotificationService
from r1_interview.interview_session import Examiner, SessionError, SessionStore


TOKENS = {name: 'synthetic-' + name + '-token-' + 'x' * 40
          for name in ['admin', 'examiner-a', 'examiner-b', 'other-app', 'admin-other-app']}


def records():
    rows = []
    for name, role, app, ref in [('admin', 'admin', 'app-a', ''),
                                  ('examiner-a', 'examiner', 'app-a', 'private-open-id-a'),
                                  ('examiner-b', 'examiner', 'app-a', 'private-open-id-b'),
                                  ('other-app', 'examiner', 'app-b', 'private-open-id-c'),
                                  ('admin-other-app', 'admin', 'app-b', '')]:
        rows.append({'principal_id': name, 'role': role, 'tenant_id': 'tenant-a', 'app_id': app,
                     'examiner_ref': ref, 'devices': ['assistant-a', 'assistant-b'],
                     'token_sha256': hashlib.sha256(TOKENS[name].encode()).hexdigest()})
    return rows


class ManagementCommands(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'interview.db'
        self.now = 1000.0
        self.store = SessionStore(self.path, clock=lambda: self.now)
        self.registry = OperatorRegistry(records())
        self.service = ManagementService(self.store, self.registry)
        self.admin = self.registry.authenticate(TOKENS['admin'])
        self.examiner = self.registry.authenticate(TOKENS['examiner-a'])
        self.counter = 0

    def command(self, principal, action, arguments=None, session_id=None, request_id=None):
        self.counter += 1
        return self.service.command(principal, action, arguments or {}, request_id or f'request-{self.counter}', session_id)

    def create(self, device='assistant-a', request_id=None):
        return self.command(self.admin, 'CREATE', {'device_id': device}, request_id=request_id)['session']['session_id']

    def ready(self):
        session_id = self.create()
        self.command(self.admin, 'BIND', {'examiner_id': 'examiner-a'}, session_id)
        self.command(self.examiner, 'CONFIGURE', {'duration_s': 60}, session_id)
        return session_id

    def running(self):
        session_id = self.ready()
        self.command(self.examiner, 'START', session_id=session_id)
        return session_id

    def scalar(self, query):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(query).fetchone()[0]

    def test_create_bind_configure_start_query_end(self):
        session_id = self.running()
        self.now += 20
        state = self.service.status(self.examiner, session_id)
        self.assertEqual(state['remaining_s'], 40)
        self.assertNotIn('private-open-id', json.dumps(state))
        result = self.command(self.examiner, 'END', session_id=session_id)
        self.assertEqual((result['session']['state'], result['session']['remaining_s']), ('ENDED', 0))

    def test_admin_and_examiner_roles_do_not_impersonate_each_other(self):
        session_id = self.ready()
        for action in ['START', 'END']:
            with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
                self.command(self.admin, action, session_id=session_id)
        for action, arguments in [('CREATE', {'device_id': 'assistant-b'}), ('BIND', {'examiner_id': 'examiner-a'}), ('VOID', {})]:
            with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
                self.command(self.examiner, action, arguments, session_id)

    def test_only_bound_examiner_can_manage_or_read(self):
        session_id = self.ready()
        other = self.registry.authenticate(TOKENS['examiner-b'])
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.service.status(other, session_id)
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.command(other, 'START', session_id=session_id)
        self.assertEqual(self.service.list_sessions(other), [])

    def test_registry_is_the_only_authority_for_role_identity_and_tokens(self):
        for token in ['', 'x' * 40, TOKENS['admin'] + 'modified']:
            with self.assertRaisesRegex(SessionError, 'UNAUTHORIZED'):
                self.registry.authenticate(token)
        forged = replace(self.examiner, role='admin')
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.command(forged, 'CREATE', {'device_id': 'assistant-a'})

    def test_cross_application_binding_and_reads_rejected(self):
        session_id = self.create()
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.command(self.admin, 'BIND', {'examiner_id': 'other-app'}, session_id)
        other_admin = self.registry.authenticate(TOKENS['admin-other-app'])
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.service.status(other_admin, session_id)
        self.assertEqual(self.service.list_sessions(other_admin), [])

    def test_cross_device_scope_is_checked_before_command(self):
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.command(self.admin, 'CREATE', {'device_id': 'unauthorized-device'})
        session_id = self.ready()
        restricted_rows = records()
        restricted_rows[1]['devices'] = ['assistant-b']
        restricted = OperatorRegistry(restricted_rows)
        service = ManagementService(self.store, restricted)
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            service.status(restricted.authenticate(TOKENS['examiner-a']), session_id)

    def test_create_replay_returns_original_session_even_after_new_scene(self):
        old = self.create(request_id='create-once')
        self.command(self.admin, 'VOID', session_id=old)
        new = self.create()
        replay = self.command(self.admin, 'CREATE', {'device_id': 'assistant-a'}, request_id='create-once')
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['session']['session_id'], old)
        self.assertEqual(replay['session']['state'], 'ENDED')
        self.assertNotEqual(old, new)

    def test_configure_replay_does_not_increment_version(self):
        session_id = self.ready()
        first = self.command(self.examiner, 'CONFIGURE', {'duration_s': 120}, session_id, 'same-config')
        replay = self.command(self.examiner, 'CONFIGURE', {'duration_s': 120}, session_id, 'same-config')
        self.assertEqual(replay['applied_version'], first['applied_version'])
        self.assertEqual(replay['session']['version'], first['session']['version'])

    def test_reused_request_id_cannot_change_payload_or_action(self):
        session_id = self.ready()
        self.command(self.examiner, 'CONFIGURE', {'duration_s': 60}, session_id, 'one-id')
        for action, arguments in [('CONFIGURE', {'duration_s': 120}), ('START', {})]:
            with self.assertRaisesRegex(SessionError, 'REQUEST_ID_CONFLICT'):
                self.command(self.examiner, action, arguments, session_id, 'one-id')
        self.assertEqual(self.service.status(self.examiner, session_id)['duration_s'], 60)

    def test_concurrent_create_retries_have_one_session_and_receipt(self):
        def create(_):
            return self.service.command(self.admin, 'CREATE', {'device_id': 'assistant-a'}, 'parallel-create')
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(create, range(8)))
        self.assertEqual(len({r['session']['session_id'] for r in results}), 1)
        self.assertEqual(self.scalar('SELECT count(*) FROM interview_sessions'), 1)
        self.assertEqual(self.scalar('SELECT count(*) FROM interview_management_requests'), 1)

    def test_start_receipt_survives_restart_and_reads_current_state(self):
        session_id = self.ready()
        first = self.command(self.examiner, 'START', session_id=session_id, request_id='start-once')
        self.now += 10
        registry = OperatorRegistry(records())
        restarted = ManagementService(SessionStore(self.path, clock=lambda: self.now), registry)
        result = restarted.command(registry.authenticate(TOKENS['examiner-a']), 'START', {}, 'start-once', session_id)
        self.assertEqual(result['session']['deadline_at'], first['session']['deadline_at'])
        self.assertEqual(result['session']['remaining_s'], 50)
        self.assertTrue(result['replayed'])

    def test_receipt_failure_rolls_back_state_and_event(self):
        session_id = self.ready()
        with patch.object(self.service, '_save_receipt', side_effect=RuntimeError('synthetic disk failure')):
            with self.assertRaises(RuntimeError):
                self.command(self.examiner, 'START', session_id=session_id, request_id='atomic-start')
        self.assertEqual(self.service.status(self.examiner, session_id)['state'], 'READY')
        self.assertEqual(self.scalar("SELECT count(*) FROM interview_events WHERE event_type='STARTED'"), 0)
        self.command(self.examiner, 'START', session_id=session_id, request_id='atomic-start')

    def test_failure_receipt_is_stable_and_new_request_can_correct_input(self):
        session_id = self.ready()
        with self.assertRaisesRegex(SessionError, 'INVALID_DURATION'):
            self.command(self.examiner, 'CONFIGURE', {'duration_s': 0}, session_id, 'bad-duration')
        self.command(self.examiner, 'CONFIGURE', {'duration_s': 120}, session_id)
        with self.assertRaisesRegex(SessionError, 'INVALID_DURATION'):
            self.command(self.examiner, 'CONFIGURE', {'duration_s': 0}, session_id, 'bad-duration')
        self.assertEqual(self.service.status(self.examiner, session_id)['duration_s'], 120)

    def test_expiry_wins_over_end_at_boundary(self):
        session_id = self.running()
        self.now += 60
        result = self.command(self.examiner, 'END', session_id=session_id)
        self.assertEqual(result['session']['state'], 'EXPIRED')
        self.assertEqual(self.scalar("SELECT count(*) FROM interview_events WHERE event_type='ENDED'"), 0)
        with self.assertRaisesRegex(SessionError, 'CONFLICT'):
            self.command(self.examiner, 'START', session_id=session_id)

    def test_admin_voids_pending_or_ready_scene_and_records_reason_type(self):
        pending = self.create()
        self.command(self.admin, 'VOID', session_id=pending)
        ready = self.ready()
        result = self.command(self.admin, 'VOID', session_id=ready)
        self.assertEqual(result['session']['state'], 'ENDED')
        self.assertEqual(self.scalar("SELECT count(*) FROM interview_events WHERE event_type='VOIDED'"), 2)

    def test_end_cancels_queued_notifications_in_same_transaction(self):
        session_id = self.running()
        notifications = NotificationService(self.store)
        context = InterviewContext(session_id, 'assistant-a', 'tenant-a')
        request = notifications.submit(context, 'HELP', 'synthetic-help')
        self.command(self.examiner, 'END', session_id=session_id)
        self.assertEqual(notifications.status(context, request['notification_id'])['state'], 'CANCELLED')

    def test_lists_expose_only_configured_examiner_ids_without_provider_ids(self):
        result = self.service.examiners(self.admin)
        self.assertEqual({row['principal_id'] for row in result}, {'examiner-a', 'examiner-b'})
        self.assertNotIn('private-open-id', json.dumps(result))

    def test_request_receipt_does_not_leak_after_principal_identity_changes(self):
        self.create(request_id='old-create')
        changed = records()
        changed[0]['tenant_id'] = 'other-tenant'
        registry = OperatorRegistry(changed)
        service = ManagementService(self.store, registry)
        with self.assertRaisesRegex(SessionError, 'REQUEST_ID_CONFLICT'):
            service.command(registry.authenticate(TOKENS['admin']), 'CREATE', {'device_id': 'assistant-a'}, 'old-create')

    def test_session_realm_is_pinned_before_binding(self):
        session_id = self.create()
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.store.bind_verified(session_id, Examiner('tenant-a', 'private-open-id-c', 'app-b'))

    def test_disabled_management_does_not_create_database(self):
        missing = self.path.with_name('not-created.db')
        self.assertIsNone(from_config({'enabled': False, 'db_path': str(missing)}))
        self.assertFalse(missing.exists())
        with self.assertRaises(ValueError):
            from_config({'enabled': 'true'})

    def test_registry_rejects_shared_tokens_for_distinct_roles(self):
        rows = records()
        rows[1]['token_sha256'] = rows[0]['token_sha256']
        with self.assertRaises(ValueError):
            OperatorRegistry(rows)

    def test_management_and_candidate_runtime_must_use_same_database(self):
        check_runtime_database(self.service, types.SimpleNamespace(sessions=self.store))
        other = types.SimpleNamespace(sessions=types.SimpleNamespace(path=str(self.path.with_name('other.db'))))
        with self.assertRaises(ValueError):
            check_runtime_database(self.service, other)

    def test_operator_token_cannot_reuse_dashboard_credential(self):
        check_dashboard_token(self.service, 'different-dashboard-token')
        with self.assertRaises(ValueError):
            check_dashboard_token(self.service, TOKENS['admin'])


if __name__ == '__main__':
    unittest.main()
