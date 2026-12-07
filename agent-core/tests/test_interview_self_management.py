"""Examiner self-service with the roster in the same durable transaction domain."""
from unittest.mock import patch
import unittest
import concurrent.futures

import test_interview_management as fixtures
from test_interview_management import records, TOKENS
from interview_management import ManagementService, OperatorRegistry
from interview_examiner_roster import ExaminerRoster
from interview_session import SessionError


class SelfManagement(unittest.TestCase):
    command = fixtures.ManagementCommands.command
    scalar = fixtures.ManagementCommands.scalar

    def setUp(self):
        fixtures.ManagementCommands.setUp(self)
        rows = records()
        for row in rows:
            row['app_id'] = 'cli_b' if row['app_id'] == 'app-b' else 'cli_a'
            if row['examiner_ref']:
                row['examiner_ref'] = 'ou_' + row['principal_id'].replace('-', '_')
        self.registry = OperatorRegistry(rows)
        self.service = ManagementService(self.store, self.registry, examiner_self_service=True)
        self.admin = self.registry.authenticate(TOKENS['admin'])
        self.examiner = self.registry.authenticate(TOKENS['examiner-a'])
        self.roster = ExaminerRoster(self.path, clock=lambda: self.now)
        self.enroll()

    def enroll(self, principal=None):
        p = principal or self.examiner
        return self.roster.redeem(self.roster.issue_code(p.app_id), p.app_id,
                                  p.examiner_ref, 'external-person-tenant', True)

    def create_self(self, key=None):
        return self.command(self.examiner, 'CREATE', {'device_id': 'assistant-a'}, request_id=key)

    def test_self_create_to_end_and_external_tenant_is_not_app_owner(self):
        result = self.create_self()
        scene = result['session']
        sid = scene['session_id']
        self.assertTrue(scene['examiner_bound'])
        with self.store._transaction() as db:
            row = self.store._get(db, sid)
            self.assertEqual((row['tenant_id'], row['app_id'], row['examiner_ref']),
                             ('tenant-a', 'cli_a', self.examiner.examiner_ref))
        self.command(self.examiner, 'CONFIGURE', {'duration_s': 60}, sid)
        self.assertEqual(self.command(self.examiner, 'START', session_id=sid)['session']['state'], 'RUNNING')
        self.assertEqual(self.command(self.examiner, 'END', session_id=sid)['session']['state'], 'ENDED')

    def test_no_binding_and_revocation_deny_new_actions_and_replay(self):
        sid = self.create_self('once')['session']['session_id']
        self.command(self.examiner, 'CONFIGURE', {'duration_s': 60}, sid)
        self.roster.revoke(self.examiner.app_id, self.examiner.examiner_ref)
        for action, args, scene, key in [('CREATE', {'device_id': 'assistant-a'}, None, 'once'),
                                         ('CONFIGURE', {'duration_s': 120}, sid, None),
                                         ('START', {}, sid, None)]:
            with self.assertRaisesRegex(SessionError, 'EXAMINER_NOT_BOUND'):
                self.command(self.examiner, action, args, scene, key)
        self.assertFalse(self.service.profile(self.examiner)['can_create'])
        self.assertEqual(self.service.status(self.examiner, sid)['state'], 'READY')
        self.assertEqual(self.command(self.examiner, 'END', session_id=sid)['session']['state'], 'ENDED')

    def test_replay_and_device_busy_do_not_duplicate_binding(self):
        first = self.create_self('once')
        replay = self.create_self('once')
        self.assertTrue(replay['replayed'])
        self.assertEqual(first['session'], replay['session'])
        with self.assertRaisesRegex(SessionError, 'CONFLICT'):
            self.create_self()
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 1)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM interview_events WHERE event_type='BOUND'"), 1)

    def test_failed_binding_rolls_back_create_and_saves_failure_receipt(self):
        with patch.object(self.store, '_bind', side_effect=SessionError('FORBIDDEN')):
            with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
                self.create_self('failed')
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 0)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_management_requests'), 1)
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.create_self('failed')
        self.assertTrue(self.create_self()['ok'])

    def test_other_examiner_cannot_manage_or_select_recipient(self):
        sid = self.create_self()['session']['session_id']
        other = self.registry.authenticate(TOKENS['examiner-b'])
        self.enroll(other)
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.service.status(other, sid)
        with self.assertRaisesRegex(SessionError, 'INVALID_ARGUMENTS'):
            self.command(self.examiner, 'CREATE', {'device_id': 'assistant-b', 'examiner_id': 'examiner-b'})
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            self.command(self.examiner, 'CREATE', {'device_id': 'unowned'})

    def test_wrong_application_roster_entry_does_not_authorize(self):
        self.roster.revoke(self.examiner.app_id, self.examiner.examiner_ref)
        self.roster.redeem(self.roster.issue_code('cli_wrong'), 'cli_wrong',
                           self.examiner.examiner_ref, 'tenant-a', False)
        with self.assertRaisesRegex(SessionError, 'EXAMINER_NOT_BOUND'):
            self.create_self()

    def test_configuration_validates_flag_and_defaults_to_legacy(self):
        with self.assertRaises(ValueError):
            ManagementService(self.store, self.registry, examiner_self_service='true')
        legacy = ManagementService(self.store, self.registry)
        with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
            legacy.command(self.examiner, 'CREATE', {'device_id': 'assistant-a'}, 'legacy')
        self.assertFalse(legacy.profile(self.examiner)['can_create'])

    def test_concurrent_self_create_with_same_key_has_one_scene(self):
        def create(_):
            return self.service.command(self.examiner, 'CREATE', {'device_id': 'assistant-a'}, 'concurrent')
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(create, range(4)))
        self.assertEqual(len({r['session']['session_id'] for r in results}), 1)
        self.assertEqual(sum(not r['replayed'] for r in results), 1)
        self.assertEqual(self.scalar('SELECT COUNT(*) FROM interview_sessions'), 1)

    def test_cancel_before_configuration_and_reenroll(self):
        sid = self.create_self()['session']['session_id']
        self.roster.revoke(self.examiner.app_id, self.examiner.examiner_ref)
        self.assertEqual(self.command(self.examiner, 'END', session_id=sid)['session']['state'], 'ENDED')
        self.enroll()
        self.assertTrue(self.service.profile(self.examiner)['can_create'])
        self.assertNotEqual(self.create_self()['session']['session_id'], sid)

    def test_http_self_flow_and_identity_injection_rejected(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from api.interview_management import router
        app = FastAPI()
        app.state.interview_management = self.service
        app.include_router(router)
        headers = {'Authorization': 'Bearer ' + TOKENS['examiner-a'], 'Idempotency-Key': 'http-once'}
        with TestClient(app) as client:
            self.assertTrue(client.get('/interview-management/me', headers=headers).json()['can_create'])
            response = client.post('/interview-management/sessions', headers=headers,
                                   json={'device_id': 'assistant-a', 'examiner_ref': 'ou_someone_else'})
            self.assertEqual(response.status_code, 422)
            response = client.post('/interview-management/sessions', headers=headers, json={'device_id': 'assistant-a'})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()['session']['examiner_bound'])
            self.assertNotIn(self.examiner.examiner_ref, response.text)
