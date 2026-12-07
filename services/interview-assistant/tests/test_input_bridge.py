"""Synthetic guarded ASR receipts; no robot, live Core or notification sends."""
import asyncio
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from r1_interview.gateway import CandidateGateway
from r1_interview.input_bridge import CaptureMetadata, CoreRejected, InputBridge, InputPolicy
from r1_interview.input_runtime import InputRuntime
from r1_interview.interview_session import Examiner, SessionStore
from r1_interview.turns import Scope


class InputBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 1000.0
        self.store = SessionStore(Path(temp.name) / 'state.db', clock=lambda: self.now)
        self.scope = Scope('assistant-b', 'tenant', 'cli_app', '/r1/asr/text')
        self.actor = Examiner('tenant', 'ou_fixture', 'cli_app')
        sid = self.store.create_pending('assistant-b', 'tenant', 'cli_app')['session_id']
        self.sid = sid
        self.store.bind_verified(sid, self.actor)
        self.store.configure(sid, self.actor, 300)
        self.store.start(sid, self.actor)
        self.gateway = CandidateGateway(self.store, self.scope)
        self.policy = InputPolicy('a'*32)
        self.sink = type('Sink', (), {})()
        self.sink.send = AsyncMock()
        self.bridge = InputBridge(self.gateway, self.policy, self.sink)
        await self.bridge.start()
        self.addAsyncCleanup(self.bridge.stop)
        self.meta = CaptureMetadata('/r1/asr/text', 'ab'*24, 'r1_asr', '/', 1, self.now)

    def raw(self, index=1, **changes):
        body = {'index': index, 'text': '还有多久', 'confidence': 0.9}
        body.update(changes)
        return json.dumps(body, ensure_ascii=False)

    async def feed(self, index=1, metadata=None, **changes):
        self.assertTrue(self.bridge.offer(self.raw(index, **changes), metadata or self.meta))
        await self.bridge.drain()

    def states(self):
        with closing(sqlite3.connect(self.store.path)) as db:
            return db.execute('SELECT state FROM interview_asr_receipts ORDER BY sample_index').fetchall()

    async def test_capture_produces_fixed_event_and_usable_capability(self):
        await self.feed(device_id='other', session_id='fake', source='other', turn_token='forged', url='https://example.invalid')
        packet = self.sink.send.await_args.args[0]
        self.assertEqual(packet['source'], 'interview:asr:assistant-b')
        envelope = json.loads(packet['text'])
        self.assertEqual(envelope['recognized_text'], '还有多久')
        self.assertNotEqual(envelope['turn_token'], 'forged')
        result = await self.gateway.call({'action': 'status', 'turn_token': envelope['turn_token']})
        self.assertEqual(result['remaining_s'], 300)
        self.assertEqual(self.states(), [('ACCEPTED',)])
        self.assertNotIn('recognized_text', packet['payload'])

    async def test_duplicate_and_out_of_order_indices_never_resend(self):
        await self.feed(5)
        await self.feed(5)
        await self.feed(4)
        await self.feed(5, text='changed')
        await self.feed(6)
        self.assertEqual(self.sink.send.await_count, 2)

    async def test_metadata_rejects_wrong_publisher_source_and_multiple_writers(self):
        for changes in [{'topic': '/other'}, {'publisher_name': 'spoof'}, {'publisher_namespace': '/other'},
                        {'publisher_count': 2}, {'publisher_count': True}, {'publisher_gid': '00'*24},
                        {'source_timestamp': 960}, {'source_timestamp': 1006}, {'source_timestamp': float('nan')}]:
            await self.feed(metadata=replace(self.meta, **changes))
        self.sink.send.assert_not_awaited()
        self.assertEqual(self.states(), [])

    async def test_changed_gid_requires_new_epoch(self):
        await self.feed()
        await self.feed(2, metadata=replace(self.meta, publisher_gid='cd'*24))
        self.assertEqual(self.sink.send.await_count, 1)
        other = InputBridge(self.gateway, InputPolicy('b'*32), self.sink)
        await other.start()
        try:
            self.assertTrue(other.offer(self.raw(2), replace(self.meta, publisher_gid='cd'*24)))
            await other.drain()
            self.assertEqual(self.sink.send.await_count, 2)
        finally:
            await other.stop()

    async def test_bad_asr_shapes_and_low_confidence_rejected(self):
        for changes in [{'index': True}, {'index': -1}, {'text': ''}, {'text': 'x'*2001},
                        {'text': 'line\nbreak'}, {'confidence': None}, {'confidence': True},
                        {'confidence': 0.5}, {'confidence': 90}, {'confidence': float('inf')}]:
            await self.feed(**changes)
        for raw in ['not json', '[]', '{}', 'x'*8193]:
            self.bridge.offer(raw, self.meta)
        await self.bridge.drain()
        self.sink.send.assert_not_awaited()

    async def test_explicit_confidence_scale(self):
        other = InputBridge(self.gateway, InputPolicy('b'*32, confidence_scale=100), self.sink)
        await other.start()
        try:
            other.offer(self.raw(confidence=90), self.meta)
            await other.drain()
            self.sink.send.assert_awaited_once()
        finally:
            await other.stop()

    async def test_restart_and_new_scene_do_not_reassign_old_voice(self):
        await self.feed()
        await self.bridge.stop()
        self.store.end(self.sid, self.actor)
        sid = self.store.create_pending('assistant-b', 'tenant', 'cli_app')['session_id']
        self.store.bind_verified(sid, self.actor)
        self.store.configure(sid, self.actor, 300)
        self.store.start(sid, self.actor)
        restarted = InputBridge(self.gateway, self.policy, self.sink)
        await restarted.start()
        try:
            restarted.offer(self.raw(), self.meta)
            await restarted.drain()
            self.assertEqual(self.sink.send.await_count, 1)
        finally:
            await restarted.stop()

    async def test_queue_wait_does_not_make_old_capture_fresh(self):
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(packet):
            entered.set()
            await release.wait()
        self.sink.send.side_effect = blocked
        self.bridge.offer(self.raw(1), self.meta)
        await entered.wait()
        self.bridge.offer(self.raw(2), self.meta)
        self.now = 1040
        release.set()
        await self.bridge.drain()
        self.assertEqual(self.sink.send.await_count, 1)

    async def test_unknown_core_result_is_persisted_without_automatic_retry(self):
        self.sink.send.side_effect = TimeoutError('synthetic sensitive error')
        await self.feed()
        await self.feed()
        self.sink.send.assert_awaited_once()
        self.assertEqual(self.states(), [('UNKNOWN',)])

    async def test_core_rejection_is_not_acceptance(self):
        self.sink.send.side_effect = CoreRejected()
        await self.feed()
        self.assertEqual(self.states(), [('REJECTED',)])

    async def test_overload_bounds_admission_and_stop_marks_inflight_unknown(self):
        entered = asyncio.Event()
        async def blocked(packet):
            entered.set()
            await asyncio.Future()
        bridge = InputBridge(self.gateway, InputPolicy('c'*32), self.sink, max_pending=1)
        await bridge.start()
        self.sink.send.side_effect = blocked
        bridge.offer(self.raw(1), self.meta)
        await entered.wait()
        self.assertFalse(bridge.offer(self.raw(2), self.meta))
        await bridge.stop()
        self.assertFalse(bridge.offer(self.raw(3), self.meta))
        self.assertEqual(self.states(), [('UNKNOWN',)])

    async def test_storage_contains_neither_text_nor_capability(self):
        await self.feed(text='synthetic private speech')
        token = json.loads(self.sink.send.await_args.args[0]['text'])['turn_token']
        with closing(sqlite3.connect(self.store.path)) as db:
            dump = '\n'.join(db.iterdump())
        self.assertNotIn('synthetic private speech', dump)
        self.assertNotIn(token, dump)

    async def test_cancel_during_source_start_drains_then_stops_source(self):
        started, release = threading.Event(), threading.Event()
        class Source:
            active = False
            def start(inner, callback):
                started.set()
                release.wait(2)
                inner.active = True
            def stop(inner):
                inner.active = False
        source = Source()
        bridge = InputBridge(self.gateway, InputPolicy('d'*32), self.sink)
        runtime = InputRuntime(bridge, source)
        task = asyncio.create_task(runtime.start())
        await asyncio.to_thread(started.wait, 2)
        task.cancel()
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(source.active)
        self.assertIsNone(bridge._task)

    async def test_stop_completes_even_if_final_receipt_update_fails(self):
        entered = asyncio.Event()
        async def blocked(packet):
            entered.set()
            await asyncio.Future()
        self.sink.send.side_effect = blocked
        self.bridge.offer(self.raw(), self.meta)
        await entered.wait()
        with patch.object(self.bridge, '_finish', side_effect=sqlite3.OperationalError('synthetic')):
            await asyncio.wait_for(self.bridge.stop(), 1)
        self.assertEqual(self.states(), [('RESERVED',)])
        # Recovery is conservative; the uncertain event is not resent.
        restarted = InputBridge(self.gateway, self.policy, self.sink)
        self.assertEqual(self.states(), [('UNKNOWN',)])

    async def test_cancel_during_reserve_drains_and_marks_receipt_unknown(self):
        original = self.bridge._reserve
        entered, release = threading.Event(), threading.Event()
        def blocked(*args):
            result = original(*args)
            entered.set()
            release.wait(2)
            return result
        with patch.object(self.bridge, '_reserve', side_effect=blocked):
            self.bridge.offer(self.raw(), self.meta)
            await asyncio.to_thread(entered.wait, 2)
            asyncio.get_running_loop().call_later(0.03, release.set)
            await asyncio.wait_for(self.bridge.stop(), 2)
        self.assertEqual(self.states(), [('UNKNOWN',)])
        self.sink.send.assert_not_awaited()

    async def test_invalid_policy_rejected(self):
        for args in [{'epoch': 'bad'}, {'epoch': 'a'*32, 'min_confidence': True},
                     {'epoch': 'a'*32, 'confidence_scale': 2}]:
            with self.assertRaises(ValueError):
                InputPolicy(**args)
