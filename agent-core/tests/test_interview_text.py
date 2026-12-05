"""Deterministic gateway/transport tests; mocked models are not accuracy evidence."""

import ast
import asyncio
from contextlib import closing
import io
import json
from pathlib import Path
import re
import sqlite3
import socket
import ssl
import sys
import tempfile
import types
import typing
import unittest
import urllib.error
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from interview_notifications import InterviewContext, NotificationService
from interview_session import Examiner, SessionStore
from interview_text import CompatibleChatModel, ModelConfig, ModelError, TextAssistant, ToolChoice
from interview_tools import CandidateTools, CandidateTurn
sys.path.insert(0, str(ROOT / 'tools'))
import interview_text_demo


class FakeModel:
    def __init__(self, choice):
        self.choice = choice
        self.calls = 0

    async def choose(self, text, instruction, tools):
        self.calls += 1
        if isinstance(self.choice, Exception):
            raise self.choice
        return self.choice


def isolated_function(relative_path, name, namespace):
    """Execute one real pure helper without importing or starting the Motus runtime."""
    source = ROOT / relative_path
    tree = ast.parse(source.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
    module = ast.Module(body=[function], type_ignores=[])
    exec(compile(module, str(source), 'exec'), namespace)
    return namespace[name]


class CandidateGateway(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 1000.0
        self.path = Path(temp.name) / 'test.db'
        self.sessions = SessionStore(self.path, clock=lambda: self.now)
        self.notifications = NotificationService(self.sessions)
        self.session_id = self.sessions.create_pending('r1-a', 'tenant-a')['session_id']
        actor = Examiner('tenant-a', 'examiner-private', 'app-private')
        self.sessions.bind_verified(self.session_id, actor)
        self.sessions.configure(self.session_id, actor, 60)
        self.sessions.start(self.session_id, actor)
        self.turn = CandidateTurn(InterviewContext(self.session_id, 'r1-a', 'tenant-a'), 'event-a')
        self.tools = CandidateTools(self.sessions, self.notifications, self.turn)

    def call(self, name, arguments):
        return asyncio.run(self.tools.dispatch(name, arguments))

    def count(self):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT count(*) FROM interview_notifications').fetchone()[0]

    def test_time_comes_from_service_without_identity_leak(self):
        self.now += 20
        result = self.call('interview_status', {})
        self.assertEqual(result['remaining_s'], 40)
        self.assertIn('0分40秒', result['message'])
        self.assertNotIn('private', json.dumps(result))

    def test_model_cannot_supply_recipient_context_or_request_id(self):
        for extra in ['examiner_ref', 'session_id', 'device_id', 'tenant_id', 'request_id', 'text']:
            with self.subTest(extra=extra):
                result = self.call('notify_examiner', {'kind': 'HELP', extra: 'injected'})
                self.assertEqual(result['code'], 'INVALID_ARGUMENTS')
        self.assertEqual(self.count(), 0)

    def test_unknown_management_shell_and_schedule_tools_not_executable(self):
        for name in ['start', 'end', 'configure', 'Bash', 'schedule_create', 'channel_reply', []]:
            with self.subTest(name=name):
                self.assertEqual(self.call(name, {})['code'], 'TOOL_NOT_ALLOWED')
        self.assertEqual(self.sessions.status(self.session_id)['state'], 'RUNNING')

    def test_management_guidance_has_no_state_change(self):
        for topic in ['START', 'END', 'DURATION', 'EXTEND', 'PAUSE', 'BIND']:
            self.assertTrue(self.call('interview_guidance', {'topic': topic})['ok'])
        state = self.sessions.status(self.session_id)
        self.assertEqual((state['state'], state['deadline_at']), ('RUNNING', 1060))

    def test_missing_or_cross_device_context_cannot_notify(self):
        for turn in [None, CandidateTurn(self.turn.context, ''),
                     CandidateTurn(InterviewContext(self.session_id, 'r1-b', 'tenant-a'), 'other-event')]:
            self.tools = CandidateTools(self.sessions, self.notifications, turn)
            self.assertFalse(self.call('notify_examiner', {'kind': 'HELP'})['ok'])
        self.assertEqual(self.count(), 0)

    def test_invalid_tool_arguments_cannot_create_notifications(self):
        for arguments in [None, [], {}, {'kind': True}, {'kind': 'REVIEW;SEND_GROUP'}, {'kind': ['HELP']}]:
            self.assertEqual(self.call('notify_examiner', arguments)['code'], 'INVALID_ARGUMENTS')
        self.assertEqual(self.count(), 0)

    def test_runtime_event_id_preserves_idempotency_after_cooldown(self):
        first = self.call('notify_examiner', {'kind': 'HELP'})
        self.now += 31
        self.tools = CandidateTools(self.sessions, self.notifications, self.turn)
        second = self.call('notify_examiner', {'kind': 'HELP'})
        self.assertEqual(first['notification_id'], second['notification_id'])
        self.assertEqual(self.count(), 1)

    def test_latest_notification_status_and_no_record_feedback(self):
        self.assertEqual(self.call('notification_status', {})['code'], 'NO_NOTIFICATION')
        first = self.call('notify_examiner', {'kind': 'REVIEW'})
        self.assertEqual(self.call('notification_status', {})['notification_id'], first['notification_id'])

    def test_storage_diagnostics_do_not_reach_candidate(self):
        with patch.object(self.notifications, 'submit', side_effect=RuntimeError('/private/secret vendor body')):
            result = self.call('notify_examiner', {'kind': 'HELP'})
        self.assertEqual(result['code'], 'SERVICE_UNAVAILABLE')
        self.assertNotIn('private', json.dumps(result))

    def test_real_motus_builder_accepts_gateway_methods(self):
        build = isolated_function('src/event/llm.py', '_build_system_tools', {'typing': typing})
        compiled = build(self.tools.named_functions())
        schemas = {entry['function']['name']: entry['function'] for entry in self.tools.schemas()}
        self.assertEqual(set(compiled), set(schemas))
        for name, tool in compiled.items():
            self.assertEqual(set(tool['schema']['parameters']['properties']),
                             set(schemas[name]['parameters']['properties']))
            self.assertEqual(tool['schema']['parameters']['required'], schemas[name]['parameters']['required'])

    def test_skill_passes_real_local_import_validator(self):
        validate = isolated_function('src/api/skills.py', 'validate_local_skill',
                                     {'json': json, 're': re, 'fastapi': types.SimpleNamespace(HTTPException=RuntimeError)})
        definition = json.loads((ROOT / 'skills/r1_interview_assistant.json').read_text())
        validated = validate(definition)
        self.assertEqual(validated['slug'], 'r1_interview_assistant')
        self.assertEqual(set(validated['requiredTools']), {name for name, _ in self.tools.named_functions()})

    def test_model_choice_executes_one_tool_and_reply_comes_from_service(self):
        model = FakeModel(ToolChoice('notify_examiner', {'kind': 'HELP'}))
        result = asyncio.run(TextAssistant(model, 'test instruction').handle('synthetic input', self.tools))
        self.assertEqual(result['result']['state'], 'QUEUED')
        self.assertEqual(result['result']['message'], '已记录，正在联系考官。')
        self.assertEqual(self.count(), 1)

    def test_plain_model_prose_cannot_claim_or_trigger_a_send(self):
        result = asyncio.run(TextAssistant(FakeModel('通知已经发送'), 'instruction').handle('test', self.tools))
        self.assertEqual(result['tool'], 'interview_clarify')
        self.assertEqual(self.count(), 0)

    def test_model_failure_and_oversized_input_do_not_mutate(self):
        model = FakeModel(RuntimeError('private API key or response'))
        assistant = TextAssistant(model, 'instruction')
        result = asyncio.run(assistant.handle('synthetic', self.tools))
        self.assertEqual(result['result']['code'], 'MODEL_UNAVAILABLE')
        self.assertNotIn('private', json.dumps(result))
        asyncio.run(assistant.handle('x' * 4001, self.tools))
        self.assertEqual(model.calls, 1)
        self.assertEqual(self.count(), 0)


class ModelTransport(unittest.TestCase):
    def setUp(self):
        self.model = CompatibleChatModel(ModelConfig('https://synthetic.invalid/v1', 'synthetic-key', 'synthetic-model'))

    def request(self, message):
        content = json.dumps({'choices': [{'message': message}]}).encode()
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.return_value = io.BytesIO(content)
            result = asyncio.run(self.model.choose('synthetic', 'instruction', []))
            request = build.return_value.open.call_args.args[0]
        return result, request

    def test_tool_call_is_parsed_using_standard_chat_format(self):
        result, request = self.request({'tool_calls': [{'function': {'name': 'notify_examiner', 'arguments': '{"kind":"HELP"}'}}]})
        self.assertEqual(result, ToolChoice('notify_examiner', {'kind': 'HELP'}))
        payload = json.loads(request.data)
        self.assertEqual(payload['tool_choice'], 'required')
        self.assertNotIn('synthetic-key', json.dumps(payload))

    def test_zero_or_multiple_calls_become_clarification(self):
        for calls in [[], [{'function': {}}, {'function': {}}]]:
            result, _ = self.request({'content': '已发送', 'tool_calls': calls})
            self.assertEqual(result, ToolChoice('interview_clarify', {}))

    def test_bad_arguments_are_rejected_without_raw_response(self):
        for arguments in ['not-json', '[]']:
            with self.assertRaises(ModelError) as caught:
                self.request({'tool_calls': [{'function': {'name': 'notify_examiner', 'arguments': arguments}}]})
            self.assertNotIn('not-json', str(caught.exception))

    def test_http_error_is_sanitized(self):
        error = urllib.error.HTTPError('https://synthetic.invalid', 401, 'private-vendor-detail', {}, io.BytesIO(b'secret'))
        with patch('urllib.request.build_opener') as build:
            build.return_value.open.side_effect = error
            with self.assertRaisesRegex(ModelError, '^HTTP_401$'):
                asyncio.run(self.model.choose('synthetic', 'instruction', []))

    def test_network_failures_have_specific_sanitized_codes(self):
        for reason, code in [(TimeoutError('private timeout detail'), 'MODEL_TIMEOUT'),
                             (socket.gaierror(-3, 'private DNS detail'), 'MODEL_DNS_FAILED'),
                             (ssl.SSLError('private TLS detail'), 'MODEL_TLS_FAILED'),
                             (ConnectionRefusedError('private connection detail'), 'MODEL_CONNECTION_FAILED')]:
            with self.subTest(code=code), patch('urllib.request.build_opener') as build:
                build.return_value.open.side_effect = urllib.error.URLError(reason)
                with self.assertRaisesRegex(ModelError, '^' + code + '$'):
                    asyncio.run(self.model.choose('synthetic', 'instruction', []))
                self.assertEqual(self.model.last_error, code)

    def test_unsafe_or_incomplete_endpoint_configuration_is_rejected(self):
        for url in ['http://synthetic.invalid', 'https://user:password@synthetic.invalid', 'https://synthetic.invalid?key=x']:
            with self.assertRaises(ValueError):
                CompatibleChatModel(ModelConfig(url, 'key', 'model'))


class EvaluationHarness(unittest.TestCase):
    def test_case_range_preserves_original_indices(self):
        cases = list(range(16))
        selected = interview_text_demo.select_cases(cases, 10, None)
        self.assertEqual([index for index, _ in selected], list(range(10, 17)))
        for start, end in [(0, 1), (17, None), (10, 9), (1, 17)]:
            with self.assertRaises(ValueError):
                interview_text_demo.select_cases(cases, start, end)

    def test_failed_report_encoding_preserves_previous_report(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'nested/report.json'
            interview_text_demo.save_report(path, {'completed': 1})
            with self.assertRaises(TypeError):
                interview_text_demo.save_report(path, {'not_json': object()})
            self.assertEqual(json.loads(path.read_text()), {'completed': 1})
            self.assertEqual(list(path.parent.glob('*.tmp')), [])

    def test_each_case_checkpoints_and_model_error_stops_without_false_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'report.json'
            test = self
            class SequencedModel:
                calls = 0
                last_error = None

                async def choose(self, text, instruction, tools):
                    previous = json.loads(path.read_text())
                    test.assertEqual(previous['completed'], self.calls)
                    self.calls += 1
                    if self.calls == 1:
                        return ToolChoice('interview_guidance', {'topic': 'PAUSE'})
                    self.last_error = 'MODEL_DNS_FAILED'
                    raise ModelError(self.last_error)

            args = types.SimpleNamespace(landing_config=None, text=None, start_case=10,
                                         end_case=12, report=str(path))
            with patch.object(interview_text_demo, 'load_config', return_value=ModelConfig('https://synthetic.invalid', 'key', 'model')), \
                    patch.object(interview_text_demo, 'CompatibleChatModel', return_value=SequencedModel()), \
                    patch('builtins.print'):
                exit_code = asyncio.run(interview_text_demo.run(args))
            report = json.loads(path.read_text())
            self.assertEqual(exit_code, 1)
            self.assertEqual((report['completed'], report['passed'], report['case_count']), (2, 1, 3))
            self.assertEqual(report['status'], 'STOPPED_ON_MODEL_ERROR')
            self.assertEqual(report['cases'][-1]['model_error_code'], 'MODEL_DNS_FAILED')


if __name__ == '__main__':
    unittest.main()
