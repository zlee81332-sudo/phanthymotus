"""Real FastAPI/ASGI requests with synthetic tokens; no Core/ROS startup.

Run with the development virtualenv containing FastAPI and httpx. Environments
without those optional test dependencies explicitly skip this module's cases.
"""

from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
try:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import auth
    from api.interview_management import router
    AVAILABLE = True
except ImportError:
    AVAILABLE = False

from interview_management import ManagementService, OperatorRegistry
from interview_session import SessionStore
from test_interview_management import records, TOKENS


@unittest.skipUnless(AVAILABLE, 'FastAPI/httpx test dependencies are not installed')
class ManagementHTTP(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 1000.0
        self.service = ManagementService(SessionStore(Path(temp.name) / 'test.db', clock=lambda: self.now),
                                         OperatorRegistry(records()))
        self.inner = FastAPI()
        self.inner.state.interview_management = self.service
        self.inner.include_router(router)

        @self.inner.get('/ordinary')
        def ordinary():
            return {'ok': True}

        @self.inner.get('/interview-management-extra/ping')
        def unrelated():
            return {'ok': True}

        self.outer = FastAPI()
        self.outer.middleware('http')(auth.auth_middleware)
        self.outer.mount('/api', self.inner)
        for patcher in [patch.object(auth, '_auth_enabled', True), patch.object(auth, '_token', 'synthetic-dashboard-token'),
                        patch.dict(sys.modules, {'peer.transport': types.SimpleNamespace(is_peer_facing=lambda path: False)})]:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(self.outer)
        self.addCleanup(self.client.close)
        self.counter = 0

    def headers(self, principal='admin', request_id=None):
        self.counter += 1
        return {'Authorization': 'Bearer ' + TOKENS[principal],
                'Idempotency-Key': request_id or f'http-{self.counter}'}

    def post(self, suffix, data, principal='admin', request_id=None):
        return self.client.post('/api/interview-management' + suffix, json=data,
                                headers=self.headers(principal, request_id))

    def create(self, request_id=None):
        response = self.post('/sessions', {'device_id': 'assistant-a'}, request_id=request_id)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()['session']['session_id']

    def ready(self):
        session = self.create()
        self.assertEqual(self.post(f'/sessions/{session}/bind', {'examiner_id': 'examiner-a'}).status_code, 200)
        self.assertEqual(self.post(f'/sessions/{session}/configure', {'duration_s': 60}, 'examiner-a').status_code, 200)
        return session

    def test_full_workflow_uses_separate_admin_and_examiner_tokens(self):
        session = self.ready()
        self.assertEqual(self.post(f'/sessions/{session}/start', {}, 'examiner-a').json()['session']['state'], 'RUNNING')
        self.now += 20
        response = self.client.get(f'/api/interview-management/sessions/{session}', headers=self.headers('examiner-a'))
        self.assertEqual(response.json()['session']['remaining_s'], 40)
        ended = self.post(f'/sessions/{session}/end', {}, 'examiner-a')
        self.assertEqual(ended.json()['session']['state'], 'ENDED')
        self.assertNotIn('private-open-id', ended.text)

    def test_missing_wrong_or_query_tokens_are_rejected(self):
        for headers, query in [({}, ''), ({'Authorization': 'Bearer wrong'}, ''),
                               ({}, '?token=' + TOKENS['admin'])]:
            response = self.client.get('/api/interview-management/me' + query, headers=headers)
            self.assertEqual(response.status_code, 401)

    def test_dashboard_token_does_not_grant_management_and_operator_token_does_not_grant_dashboard(self):
        dashboard = {'Authorization': 'Bearer synthetic-dashboard-token'}
        self.assertEqual(self.client.get('/api/ordinary', headers=dashboard).status_code, 200)
        self.assertEqual(self.client.get('/api/interview-management/me', headers=dashboard).status_code, 401)
        self.assertEqual(self.client.get('/api/ordinary', headers=self.headers()).status_code, 401)
        self.assertEqual(self.client.get('/api/interview-management/me', headers=self.headers()).status_code, 200)

    def test_management_still_authenticates_when_dashboard_auth_is_disabled(self):
        with patch.object(auth, '_auth_enabled', False):
            self.assertEqual(self.client.get('/api/interview-management/me').status_code, 401)
            self.assertEqual(self.client.get('/api/interview-management/me', headers=self.headers()).status_code, 200)

    def test_role_and_provider_identity_in_body_are_not_trusted(self):
        response = self.post('/sessions', {'device_id': 'assistant-a', 'role': 'admin'}, 'examiner-a')
        self.assertEqual(response.status_code, 422)
        session = self.create()
        response = self.post(f'/sessions/{session}/bind', {'examiner_id': 'examiner-a', 'open_id': 'forged'})
        self.assertEqual(response.status_code, 422)

    def test_examiner_cannot_create_bind_or_void(self):
        self.assertEqual(self.post('/sessions', {'device_id': 'assistant-a'}, 'examiner-a').status_code, 403)
        session = self.create()
        self.assertEqual(self.post(f'/sessions/{session}/bind', {'examiner_id': 'examiner-a'}, 'examiner-a').status_code, 403)
        self.assertEqual(self.post(f'/sessions/{session}/void', {}, 'examiner-a').status_code, 403)

    def test_admin_cannot_impersonate_bound_examiner_start(self):
        session = self.ready()
        response = self.post(f'/sessions/{session}/start', {})
        self.assertEqual(response.status_code, 403)

    def test_wrong_examiner_and_application_cannot_read_or_start(self):
        session = self.ready()
        for principal in ['examiner-b', 'other-app', 'admin-other-app']:
            self.assertEqual(self.client.get(f'/api/interview-management/sessions/{session}',
                                             headers=self.headers(principal)).status_code, 403)
        self.assertEqual(self.post(f'/sessions/{session}/start', {}, 'examiner-b').status_code, 403)

    def test_http_replay_is_idempotent_and_payload_changes_conflict(self):
        first = self.create('same-create')
        repeated = self.post('/sessions', {'device_id': 'assistant-a'}, request_id='same-create')
        self.assertTrue(repeated.json()['replayed'])
        self.assertEqual(repeated.json()['session']['session_id'], first)
        changed = self.post('/sessions', {'device_id': 'assistant-b'}, request_id='same-create')
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.json()['detail']['code'], 'REQUEST_ID_CONFLICT')

    def test_idempotency_key_cannot_be_reused_for_different_action(self):
        session = self.ready()
        self.post(f'/sessions/{session}/configure', {'duration_s': 60}, 'examiner-a', 'one-command')
        response = self.post(f'/sessions/{session}/start', {}, 'examiner-a', 'one-command')
        self.assertEqual(response.status_code, 409)

    def test_missing_key_boolean_duration_and_extra_fields_are_rejected(self):
        session = self.ready()
        missing_key = self.client.post(f'/api/interview-management/sessions/{session}/start', json={},
                                       headers={'Authorization': 'Bearer ' + TOKENS['examiner-a']})
        self.assertEqual(missing_key.status_code, 422)
        for value in [True, '60', 1.5]:
            self.assertEqual(self.post(f'/sessions/{session}/configure', {'duration_s': value}, 'examiner-a').status_code, 422)
        self.assertEqual(self.post(f'/sessions/{session}/start', {'examiner_ref': 'forged'}, 'examiner-a').status_code, 422)

    def test_admin_can_void_pending_scene(self):
        session = self.create()
        result = self.post(f'/sessions/{session}/void', {})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['session']['state'], 'ENDED')

    def test_disabled_feature_has_no_accessible_management_service(self):
        self.inner.state.interview_management = None
        response = self.client.get('/api/interview-management/me', headers=self.headers())
        self.assertEqual(response.status_code, 404)

    def test_start_replay_reports_current_ended_state_instead_of_stale_running(self):
        session = self.ready()
        self.post(f'/sessions/{session}/start', {}, 'examiner-a', 'original-start')
        self.post(f'/sessions/{session}/end', {}, 'examiner-a')
        replay = self.post(f'/sessions/{session}/start', {}, 'examiner-a', 'original-start')
        self.assertEqual(replay.json()['session']['state'], 'ENDED')
        self.assertTrue(replay.json()['replayed'])

    def test_lists_and_me_return_only_allowed_operator_information(self):
        me = self.client.get('/api/interview-management/me', headers=self.headers('examiner-a'))
        self.assertEqual(me.json()['role'], 'examiner')
        examiners = self.client.get('/api/interview-management/examiners', headers=self.headers())
        self.assertEqual(examiners.status_code, 200)
        self.assertNotIn('private-open-id', examiners.text)
        self.assertEqual(self.client.get('/api/interview-management/examiners', headers=self.headers('examiner-a')).status_code, 403)
        self.assertEqual(self.client.get('/api/interview-management/sessions', headers=self.headers('examiner-b')).json(), {'sessions': []})

    def test_auth_exemption_is_limited_to_management_router(self):
        response = self.client.get('/api/interview-management-extra/ping', headers=self.headers())
        self.assertEqual(response.status_code, 401)

    def test_encoded_parent_paths_cannot_turn_operator_token_into_dashboard_access(self):
        for path in ['/api/interview-management/%2e%2e/ordinary',
                     '/api/interview-management/..%2fordinary']:
            response = self.client.get(path, headers=self.headers())
            self.assertIn(response.status_code, (401, 404))

    def test_unknown_session_returns_no_internal_diagnostics(self):
        response = self.client.get('/api/interview-management/sessions/missing', headers=self.headers())
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()['detail']['code'], 'NO_SESSION')


if __name__ == '__main__':
    unittest.main()
