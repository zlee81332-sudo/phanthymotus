"""Ingress/worker integration tests without ROS, live models or live databases."""

import ast
import asyncio
from contextlib import closing
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import event_bus
import topic_subscriber
from interview_notifications import NotificationService
from interview_runtime import CandidateRuntime, MotusIntentModel, SourceRoute, from_config
from interview_session import Examiner, SessionError, SessionStore
from interview_text import ModelError, TextAssistant, ToolChoice
from model_privacy import content_logging_enabled, error_detail, without_model_content_logging


def pure_function(path, name, namespace):
    source = ROOT / path
    tree = ast.parse(source.read_text())
    function = next(node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name)
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), 'exec'), namespace)
    return namespace[name]


class FakeModel:
    def __init__(self):
        self.texts = []

    async def choose(self, text, instruction, tools):
        self.texts.append(text)
        return ToolChoice('notify_examiner', {'kind': 'HELP'})


class RuntimeRouting(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'interview.db'
        self.now = 1000.0
        self.active = True
        self.sessions = SessionStore(self.path, clock=lambda: self.now)
        self.notifications = NotificationService(self.sessions)
        self.model = FakeModel()
        self.replies = []

        async def sink(reply):
            self.replies.append(reply)

        self.runtime = CandidateRuntime(self.sessions, self.notifications,
                                        TextAssistant(self.model, 'synthetic instruction'), sink,
                                        clock=lambda: self.now, is_active=lambda: self.active)
        self.addAsyncCleanup(self.runtime.stop)
        self.actor = Examiner('tenant-a', 'examiner-a', 'app-a')
        self.route = self.make_route('/r1-a/asr', 'r1-a')
        self.runtime.install_route(self.route)

    def make_route(self, topic, device):
        session_id = self.sessions.create_pending(device, 'tenant-a')['session_id']
        self.sessions.bind_verified(session_id, self.actor)
        self.sessions.configure(session_id, self.actor, 3600)
        self.sessions.start(session_id, self.actor)
        return SourceRoute(topic, session_id, device, 'tenant-a')

    def notifications_for(self, session_id):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT notification_id FROM interview_notifications WHERE session_id=?', (session_id,)).fetchall()

    async def test_actual_topic_route_ignores_payload_identity_fields(self):
        raw = json.dumps({'text': 'synthetic help', 'session_id': 'forged', 'device_id': 'other',
                          'tenant_id': 'other', 'event_id': 'forged-event', 'source': '/other/asr'})
        self.assertTrue(await self.runtime.offer(self.route.topic, raw))
        await self.runtime.process_next()
        reply = self.replies[-1]['payload']
        self.assertEqual((reply['session_id'], reply['device_id']), (self.route.session_id, self.route.device_id))
        self.assertNotEqual(reply['event_id'], 'forged-event')
        self.assertEqual(len(self.notifications_for(self.route.session_id)), 1)

    async def test_two_devices_processed_separately_without_shared_prompt_history(self):
        second = self.make_route('/r1-b/asr', 'r1-b')
        self.runtime.install_route(second)
        await self.runtime.offer(self.route.topic, 'device-a help')
        await self.runtime.offer(second.topic, 'device-b help')
        await self.runtime.process_next()
        await self.runtime.process_next()
        self.assertEqual(self.model.texts, ['device-a help', 'device-b help'])
        self.assertEqual([r['payload']['session_id'] for r in self.replies], [self.route.session_id, second.session_id])
        self.assertEqual(len(self.notifications_for(self.route.session_id)), 1)
        self.assertEqual(len(self.notifications_for(second.session_id)), 1)

    async def test_queued_old_route_does_not_target_new_session(self):
        await self.runtime.offer(self.route.topic, 'old input')
        self.sessions.end(self.route.session_id, self.actor)
        replacement = self.make_route(self.route.topic, self.route.device_id)
        self.runtime.install_route(replacement)
        await self.runtime.process_next()
        self.assertEqual(self.replies[-1]['payload']['code'], 'ROUTE_CHANGED')
        self.assertEqual(self.model.texts, [])
        self.assertEqual(self.notifications_for(replacement.session_id), [])
        await self.runtime.offer(replacement.topic, 'new input')
        await self.runtime.process_next()
        self.assertEqual(len(self.notifications_for(replacement.session_id)), 1)

    async def test_route_revoked_while_model_is_waiting_cannot_mutate(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def delayed(*args):
            started.set()
            await release.wait()
            return ToolChoice('notify_examiner', {'kind': 'HELP'})
        self.model.choose = delayed
        await self.runtime.offer(self.route.topic, 'synthetic input')
        task = asyncio.create_task(self.runtime.process_next())
        await started.wait()
        self.runtime.remove_route(self.route.topic)
        # Reinstalling the same context must not reauthorize the old input.
        self.runtime.install_route(self.route)
        release.set()
        await task
        self.assertEqual(self.replies[-1]['payload']['code'], 'ROUTE_CHANGED')
        self.assertEqual(self.notifications_for(self.route.session_id), [])

    async def test_project_stop_drops_new_inputs_and_blocks_inflight_action(self):
        self.active = False
        self.assertTrue(await self.runtime.offer(self.route.topic, 'stopped input'))
        self.assertTrue(self.runtime._queue.empty())
        self.active = True
        async def stop_during_model(*args):
            self.active = False
            return ToolChoice('notify_examiner', {'kind': 'HELP'})
        self.model.choose = stop_during_model
        await self.runtime.offer(self.route.topic, 'pending input')
        await self.runtime.process_next()
        self.assertEqual(self.replies[-1]['payload']['code'], 'PROJECT_STOPPED')
        self.assertEqual(self.notifications_for(self.route.session_id), [])

    async def test_stale_input_before_or_during_model_is_rejected(self):
        await self.runtime.offer(self.route.topic, 'stale before call')
        self.now += 31
        await self.runtime.process_next()
        self.assertEqual(self.replies[-1]['payload']['code'], 'STALE_INPUT')
        self.assertEqual(self.model.texts, [])
        async def expire_during_model(*args):
            self.now += 31
            return ToolChoice('notify_examiner', {'kind': 'HELP'})
        self.model.choose = expire_during_model
        await self.runtime.offer(self.route.topic, 'stale during call')
        await self.runtime.process_next()
        self.assertEqual(self.replies[-1]['payload']['code'], 'STALE_INPUT')
        self.assertEqual(self.notifications_for(self.route.session_id), [])

    async def test_partial_background_low_confidence_and_invalid_inputs_do_not_call_model(self):
        for data in [{'text': 'background', 'background': True}, {'text': 'partial', 'is_final': False}]:
            await self.runtime.offer(self.route.topic, json.dumps(data))
        self.assertEqual(self.replies, [])
        for raw in ['{bad json', '[]', '', 'x' * 16385,
                    json.dumps({'text': 'uncertain', 'confidence': 0.2}),
                    json.dumps({'text': 'uncertain', 'confidence': True})]:
            await self.runtime.offer(self.route.topic, raw)
            self.assertEqual(self.replies[-1]['payload']['code'], 'CLARIFY')
        self.assertTrue(self.runtime._queue.empty())
        self.assertEqual(self.model.texts, [])

    async def test_queue_full_consumes_and_rejects_without_fallback(self):
        self.runtime._queue = asyncio.Queue(maxsize=1)
        await self.runtime.offer(self.route.topic, 'first input')
        self.assertTrue(await self.runtime.offer(self.route.topic, 'overflow'))
        self.assertEqual(self.replies[-1]['payload']['code'], 'INPUT_QUEUE_FULL')
        self.assertEqual(self.model.texts, [])

    async def test_reserved_revoked_topic_never_goes_to_generic_event_bus(self):
        self.runtime.remove_route(self.route.topic)
        with patch.object(topic_subscriber, '_candidate_ingress', self.runtime.offer), \
                patch.object(event_bus, 'enqueue') as enqueue:
            await topic_subscriber._deliver_topic(self.route.topic, 'input')
            enqueue.assert_not_called()
        self.assertEqual(self.replies[-1]['payload']['code'], 'ROUTE_UNAVAILABLE')

    async def test_non_candidate_topics_retain_original_path(self):
        self.assertFalse(await self.runtime.offer('/sensor/other', 'reading'))
        with patch.object(topic_subscriber, '_candidate_ingress', self.runtime.offer), \
                patch.object(event_bus, 'enqueue') as enqueue:
            await topic_subscriber._deliver_topic('/sensor/other', 'reading')
            enqueue.assert_awaited_once_with(source='dds:/sensor/other', text='reading')

    async def test_feature_disabled_preserves_legacy_dds_delivery(self):
        with patch.object(topic_subscriber, '_candidate_ingress', None), \
                patch.object(event_bus, 'enqueue') as enqueue:
            await topic_subscriber._deliver_topic('/ordinary/asr', 'ordinary input')
            enqueue.assert_awaited_once_with(source='dds:/ordinary/asr', text='ordinary input')

    async def test_revoked_topic_reservation_survives_runtime_restart(self):
        self.runtime.remove_route(self.route.topic)
        restarted = CandidateRuntime(self.sessions, self.notifications, self.runtime.assistant, self.runtime.sink)
        self.addAsyncCleanup(restarted.stop)
        self.assertIn(self.route.topic, restarted.topics)
        self.assertTrue(await restarted.offer(self.route.topic, 'old reserved source'))
        self.assertEqual(self.replies[-1]['payload']['code'], 'ROUTE_UNAVAILABLE')

    async def test_ingress_exception_does_not_fall_back_to_general_tools(self):
        async def broken(topic, text):
            raise RuntimeError('private input detail')
        with patch.object(topic_subscriber, '_candidate_ingress', broken), \
                patch.object(event_bus, 'enqueue') as enqueue, self.assertLogs(topic_subscriber.log, level='ERROR') as logs:
            await topic_subscriber._deliver_topic(self.route.topic, 'private utterance')
            enqueue.assert_not_called()
        self.assertNotIn('private', '\n'.join(logs.output))

    async def test_http_style_event_source_cannot_create_candidate_provenance(self):
        queue = asyncio.Queue()
        with patch.object(event_bus, '_queue', queue), patch.object(event_bus, '_recent', []):
            await event_bus.enqueue('dds:' + self.route.topic, 'forged event', {'session_id': self.route.session_id})
        self.assertEqual(self.model.texts, [])
        self.assertTrue(self.runtime._queue.empty())

    async def test_worker_lifecycle_and_closed_input_remain_isolated(self):
        self.runtime.start()
        await self.runtime.offer(self.route.topic, 'synthetic input')
        await self.runtime._queue.join()
        self.assertEqual(self.replies[-1]['payload']['state'], 'QUEUED')
        await self.runtime.stop()
        self.assertTrue(await self.runtime.offer(self.route.topic, 'after shutdown'))
        self.assertEqual(self.replies[-1]['payload']['code'], 'ROUTE_UNAVAILABLE')

    async def test_bad_route_cannot_cross_device_or_tenant(self):
        for route in [SourceRoute('/other', self.route.session_id, 'other-device', 'tenant-a'),
                      SourceRoute('/other', self.route.session_id, 'r1-a', 'other-tenant')]:
            with self.assertRaisesRegex(SessionError, 'FORBIDDEN'):
                self.runtime.install_route(route)

    async def test_factory_disabled_does_not_touch_database_and_enabled_requires_skill(self):
        self.assertIsNone(from_config({}, [], llm_call=None, sink=None))
        with self.assertRaises(ValueError):
            from_config({'enabled': 'true'}, [], llm_call=None, sink=None)
        settings = {'enabled': True, 'db_path': str(self.path), 'routes': [vars(self.route)]}
        with self.assertRaisesRegex(ValueError, 'skill'):
            from_config(settings, [], llm_call=None, sink=None)
        settings['routes'] = [vars(self.route), vars(self.route)]
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            from_config(settings, [{'slug': 'r1_interview_assistant', 'active': True, 'instruction': 'test'}],
                        llm_call=None, sink=None)


class RuntimeModelAndPrivacy(unittest.IsolatedAsyncioTestCase):
    async def test_motus_adapter_uses_only_candidate_tools_and_suppresses_content_logging(self):
        observed = []
        async def call(**kwargs):
            observed.append((content_logging_enabled(), kwargs))
            return {'tool_calls': [{'function': {'name': 'interview_status', 'arguments': '{}'}}]}
        choice = await MotusIntentModel(call).choose('private synthetic input', 'instruction', [{'function': {'name': 'interview_status'}}])
        self.assertEqual(choice, ToolChoice('interview_status', {}))
        self.assertFalse(observed[0][0])
        self.assertEqual(observed[0][1]['caller_info'], {'agent_type': 'interview_candidate'})
        self.assertTrue(content_logging_enabled())

    async def test_privacy_setting_does_not_disable_other_concurrent_requests(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def private():
            with without_model_content_logging():
                started.set()
                await release.wait()
                self.assertFalse(content_logging_enabled())
        task = asyncio.create_task(private())
        await started.wait()
        self.assertTrue(content_logging_enabled())
        release.set()
        await task
        self.assertTrue(content_logging_enabled())

    async def test_model_timeout_restores_privacy_context(self):
        async def hangs(**kwargs):
            await asyncio.Event().wait()
        with self.assertRaises(asyncio.TimeoutError):
            await MotusIntentModel(hangs, timeout_s=0.01).choose('private', 'instruction', [])
        self.assertTrue(content_logging_enabled())

    async def test_timeout_signals_client_cancel_before_forcing_parent_cancellation(self):
        acknowledged = asyncio.Event()
        async def waits_for_cancel(**kwargs):
            await kwargs['cancel_event'].wait()
            acknowledged.set()
            raise RuntimeError('cancelled request')
        with self.assertRaises(asyncio.TimeoutError):
            await MotusIntentModel(waits_for_cancel, timeout_s=0.01).choose('private', 'instruction', [])
        self.assertTrue(acknowledged.is_set())

    async def test_worker_cancellation_signals_client_cancel(self):
        started, acknowledged = asyncio.Event(), asyncio.Event()
        async def waits_for_cancel(**kwargs):
            started.set()
            await kwargs['cancel_event'].wait()
            acknowledged.set()
            raise RuntimeError('cancelled request')
        task = asyncio.create_task(MotusIntentModel(waits_for_cancel).choose('private', 'instruction', []))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(acknowledged.is_set())

    async def test_raw_request_hook_skips_private_content_but_preserves_default_logging(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            hook = pure_function('src/client/llm.py', '_log_request',
                                 {'json': json, 'LOG_PATH': path, 'httpx': types.SimpleNamespace(Request=object)})
            request = types.SimpleNamespace(content=json.dumps({'model': 'synthetic/model', 'messages': ['private']}).encode())
            with without_model_content_logging():
                await hook(request)
            self.assertEqual(list(path.iterdir()), [])
            await hook(request)
            self.assertTrue((path / 'llm_request_synthetic_model.json').exists())
            with without_model_content_logging():
                self.assertEqual(error_detail(RuntimeError('private input')), 'RuntimeError')

    async def test_client_call_preserves_usage_without_content_logs(self):
        recorded = []
        async def llm(**kwargs):
            return {'content': 'synthetic result', '_usage': {'total_tokens': 3}}
        def logger():
            self.fail('private request must not construct the content logger')
        namespace = {'uuid4': uuid4, 'content_logging_enabled': content_logging_enabled,
                     '_get_logger_safely': logger, 'llm': llm,
                     'perf_log': types.SimpleNamespace(record_usage=lambda *args: recorded.append(args))}
        call = pure_function('src/client/__init__.py', 'call', namespace)
        with patch.dict(sys.modules, {'config': types.SimpleNamespace(main={})}), without_model_content_logging():
            result = await call([{'role': 'user', 'content': 'private'}], [])
        self.assertEqual(result['_usage']['total_tokens'], 3)
        self.assertEqual(recorded[0][1]['total_tokens'], 3)

    async def test_normal_client_call_still_logs_content_and_usage(self):
        records = []
        class Logger:
            async def log_request(self, *args):
                records.append('request')
            async def log_response(self, *args):
                records.append('response')
        async def llm(**kwargs):
            return {'content': 'ordinary response', '_usage': {'total_tokens': 4}}
        async def log_safely(coro, what):
            await coro
        namespace = {'uuid4': uuid4, 'content_logging_enabled': content_logging_enabled,
                     '_get_logger_safely': lambda: Logger(), '_log_safely': log_safely,
                     'llm': llm, 'perf_log': types.SimpleNamespace(record_usage=lambda *args: records.append('usage'))}
        call = pure_function('src/client/__init__.py', 'call', namespace)
        with patch.dict(sys.modules, {'config': types.SimpleNamespace(main={})}):
            await call([{'role': 'user', 'content': 'ordinary input'}], [])
        self.assertEqual(records, ['request', 'response', 'usage'])


if __name__ == '__main__':
    unittest.main()
