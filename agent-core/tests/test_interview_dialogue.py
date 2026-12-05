"""Deterministic clarification-state tests; fake choices do not measure language accuracy."""

import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from interview_dialogue import DialogueAssistant
from interview_notifications import Accepted, InterviewContext, NotificationService
from interview_runtime import CandidateRuntime, SourceRoute
from interview_session import Examiner, SessionStore
from interview_text import ToolChoice
from interview_tools import CandidateTools, CandidateTurn


ASK = ToolChoice('interview_clarify', {'mode': 'ASK'})
DISMISS = ToolChoice('interview_clarify', {'mode': 'DISMISS'})
HELP = ToolChoice('notify_examiner', {'kind': 'HELP'})
REVIEW = ToolChoice('notify_examiner', {'kind': 'REVIEW'})


class ScriptedModel:
    def __init__(self, choices):
        self.choices = list(choices)
        self.instructions = []

    async def choose(self, text, instruction, tools):
        self.instructions.append(instruction)
        choice = self.choices.pop(0)
        if isinstance(choice, Exception):
            raise choice
        return choice


class ClarificationDialogue(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'test.db'
        self.now = 1000.0
        self.sessions = SessionStore(self.path, clock=lambda: self.now)
        self.notifications = NotificationService(self.sessions)
        self.actor = Examiner('tenant-a', 'examiner-a', 'app-a')
        self.context = self.make_context('assistant-r1-a')
        self.counter = 0

    def make_context(self, device):
        session = self.sessions.create_pending(device, 'tenant-a')['session_id']
        self.sessions.bind_verified(session, self.actor)
        self.sessions.configure(session, self.actor, 3600)
        self.sessions.start(session, self.actor)
        return InterviewContext(session, device, 'tenant-a')

    def assistant(self, choices, **kwargs):
        self.model = ScriptedModel(choices)
        self.dialogue = DialogueAssistant(self.model, 'base instructions', clock=lambda: self.now, **kwargs)
        return self.dialogue

    async def speak(self, text, *, context=None, event_id=None):
        self.counter += 1
        turn = CandidateTurn(context or self.context, event_id or f'event-{self.counter}')
        return await self.dialogue.handle(text, CandidateTools(self.sessions, self.notifications, turn))

    def count(self, context=None):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute('SELECT count(*) FROM interview_notifications WHERE session_id=?',
                              ((context or self.context).session_id,)).fetchone()[0]

    async def test_second_option_after_clarification_requests_help(self):
        self.assistant([ASK, HELP])
        first = await self.speak('帮我一下')
        second = await self.speak('第二种')
        self.assertEqual(first['result']['code'], 'CLARIFY')
        self.assertEqual(second['result']['kind'], 'HELP')
        self.assertTrue(second['clarification_context_used'])
        self.assertIn('可信运行时的本场澄清上下文', self.model.instructions[-1])
        self.assertEqual(self.count(), 1)

    async def test_third_option_requests_review_without_stopping_timer(self):
        self.assistant([ASK, REVIEW])
        await self.speak('搞定了')
        result = await self.speak('第三种')
        self.assertEqual(result['result']['kind'], 'REVIEW')
        self.assertEqual(self.sessions.status(self.context.session_id)['state'], 'RUNNING')

    async def test_bare_yes_does_not_choose_any_of_three_options(self):
        self.assistant([ASK])
        await self.speak('帮我一下')
        for text in ['是的', '对', '确认']:
            self.assertEqual((await self.speak(text))['result']['code'], 'CLARIFY')
        self.assertEqual(len(self.model.instructions), 1)
        self.assertEqual(self.count(), 0)

    async def test_ordinal_without_context_does_not_call_model_or_notify(self):
        self.assistant([])
        self.assertEqual((await self.speak('第二种'))['result']['code'], 'CLARIFY')
        self.assertEqual(self.model.instructions, [])
        self.assertEqual(self.count(), 0)

    async def test_expired_context_requires_new_clarification(self):
        self.assistant([ASK], ttl_s=20)
        await self.speak('帮我一下')
        self.now += 20
        result = await self.speak('第二种')
        self.assertEqual(result['result']['code'], 'CLARIFY')
        self.assertEqual(len(self.model.instructions), 1)
        self.assertEqual(self.count(), 0)

    async def test_dismiss_clears_pending_context_without_sending(self):
        self.assistant([ASK, DISMISS])
        await self.speak('帮我一下')
        dismissed = await self.speak('先不用找人了')
        self.assertEqual(dismissed['result']['code'], 'DISMISSED')
        self.assertEqual((await self.speak('第二种'))['result']['code'], 'CLARIFY')
        self.assertEqual(self.count(), 0)

    async def test_other_device_cannot_use_first_devices_pending_question(self):
        other = self.make_context('assistant-r1-b')
        self.assistant([ASK, HELP])
        await self.speak('帮我一下')
        result = await self.speak('第二种', context=other)
        self.assertEqual(result['result']['code'], 'CLARIFY')
        self.assertEqual(self.count(other), 0)
        self.assertEqual((await self.speak('第二种'))['result']['kind'], 'HELP')

    async def test_completed_session_cannot_reuse_pending_confirmation(self):
        self.assistant([ASK])
        await self.speak('帮我一下')
        self.sessions.end(self.context.session_id, self.actor)
        result = await self.speak('第二种')
        self.assertEqual(result['result']['code'], 'CLARIFY')
        self.assertEqual(self.count(), 0)

    async def test_ready_session_can_clarify_a_time_query_without_starting(self):
        session = self.sessions.create_pending('assistant-before-start', 'tenant-a')['session_id']
        self.sessions.bind_verified(session, self.actor)
        self.sessions.configure(session, self.actor, 3600)
        context = InterviewContext(session, 'assistant-before-start', 'tenant-a')
        self.assistant([ASK, ToolChoice('interview_status', {})])
        await self.speak('帮我一下', context=context)
        result = await self.speak('第一种', context=context)
        self.assertEqual(result['result']['state'], 'READY')
        self.assertEqual(self.sessions.status(session)['state'], 'READY')
        self.assertEqual(self.count(context), 0)

    async def test_duplicate_event_reuses_choice_and_refreshes_notification_state(self):
        self.assistant([ASK, HELP])
        await self.speak('帮我一下', event_id='first')
        submitted = await self.speak('第二种', event_id='second')
        class Sender:
            async def send(self, delivery):
                return Accepted('synthetic-message')
        await self.notifications.dispatch(self.notifications.claim(), Sender())
        self.now += 31
        replay = await self.speak('第二种', event_id='second')
        self.assertTrue(replay['replayed'])
        self.assertEqual(replay['result']['notification_id'], submitted['result']['notification_id'])
        self.assertEqual(replay['result']['state'], 'SENT')
        self.assertEqual(self.count(), 1)
        self.assertEqual(len(self.model.instructions), 2)

    async def test_replay_cannot_change_text_or_refresh_pending_deadline(self):
        self.assistant([ASK])
        await self.speak('帮我一下', event_id='same-event')
        state = next(iter(self.dialogue._states.values()))
        deadline = state.pending_until
        self.now += 10
        await self.speak('帮我一下', event_id='same-event')
        self.assertEqual(state.pending_until, deadline)
        changed = await self.speak('第二种', event_id='same-event')
        self.assertEqual(changed['result']['code'], 'EVENT_REPLAY_MISMATCH')
        self.assertEqual(self.count(), 0)

    async def test_context_and_event_cache_are_bounded(self):
        other = self.make_context('assistant-r1-b')
        self.assistant([ASK, ASK, ASK], max_sessions=1, max_events=1)
        await self.speak('first ambiguous')
        await self.speak('second ambiguous')
        self.assertEqual(len(next(iter(self.dialogue._states.values())).decisions), 1)
        await self.speak('other ambiguous', context=other)
        self.assertEqual(len(self.dialogue._states), 1)
        self.assertEqual((await self.speak('第二种'))['result']['code'], 'CLARIFY')
        self.assertEqual(self.count(), 0)

    async def test_raw_candidate_content_is_not_retained_or_sent_in_followup_prompt(self):
        self.assistant([ASK, HELP])
        secret = 'synthetic-private-answer-not-for-history'
        await self.speak(secret)
        await self.speak('第二种')
        self.assertNotIn(secret, self.model.instructions[-1])
        self.assertNotIn(secret, repr(self.dialogue._states))
        self.assertNotIn(secret.encode(), self.path.read_bytes())

    async def test_model_failure_clears_pending_context(self):
        self.assistant([ASK, RuntimeError('private provider failure')])
        await self.speak('ambiguous')
        result = await self.speak('helpful followup')
        self.assertEqual(result['result']['code'], 'MODEL_UNAVAILABLE')
        self.assertEqual((await self.speak('第二种'))['result']['code'], 'CLARIFY')
        self.assertEqual(self.count(), 0)

    async def test_forget_during_model_wait_blocks_the_old_confirmation(self):
        self.assistant([ASK])
        await self.speak('ambiguous')
        started, release = asyncio.Event(), asyncio.Event()
        async def delayed(*args):
            started.set()
            await release.wait()
            return HELP
        self.model.choose = delayed
        task = asyncio.create_task(self.speak('第二种'))
        await started.wait()
        self.dialogue.forget(self.context)
        release.set()
        result = await task
        self.assertEqual(result['result']['code'], 'DIALOGUE_CHANGED')
        self.assertEqual(self.count(), 0)

    async def test_clarification_expiring_during_model_wait_cannot_send(self):
        self.assistant([ASK], ttl_s=10)
        await self.speak('ambiguous')
        async def delayed(*args):
            self.now += 10
            return HELP
        self.model.choose = delayed
        result = await self.speak('第二种')
        self.assertEqual(result['result']['code'], 'CLARIFICATION_EXPIRED')
        self.assertEqual(self.count(), 0)

    async def test_same_session_parallel_inputs_are_serialized(self):
        self.assistant([])
        started, release = asyncio.Event(), asyncio.Event()
        instructions = []
        async def ordered(text, instruction, tools):
            instructions.append(instruction)
            if text == 'ambiguous':
                started.set()
                await release.wait()
                return ASK
            return HELP
        self.model.choose = ordered
        first = asyncio.create_task(self.speak('ambiguous'))
        await started.wait()
        second = asyncio.create_task(self.speak('第二种'))
        release.set()
        await asyncio.gather(first, second)
        self.assertIn('可信运行时的本场澄清上下文', instructions[-1])
        self.assertEqual(self.count(), 1)

    async def test_invalid_model_arguments_are_not_cached_as_private_history(self):
        self.assistant([ToolChoice('notify_examiner', {'kind': 'HELP', 'text': 'private-answer'})])
        result = await self.speak('ambiguous')
        self.assertEqual(result['result']['code'], 'INVALID_ARGUMENTS')
        self.assertFalse(next(iter(self.dialogue._states.values())).decisions)
        self.assertEqual(self.count(), 0)

    async def test_runtime_route_revocation_and_shutdown_clear_dialogue_state(self):
        self.assistant([ASK, ASK])
        replies = []
        async def sink(reply):
            replies.append(reply)
        runtime = CandidateRuntime(self.sessions, self.notifications, self.dialogue, sink, clock=lambda: self.now)
        self.addAsyncCleanup(runtime.stop)
        route = SourceRoute('/synthetic/asr', self.context.session_id, self.context.device_id, self.context.tenant_id)
        runtime.install_route(route)
        await runtime.offer(route.topic, 'ambiguous')
        await runtime.process_next()
        self.assertTrue(self.dialogue._states)
        runtime.remove_route(route.topic)
        self.assertFalse(self.dialogue._states)
        runtime.install_route(route)
        await runtime.offer(route.topic, 'ambiguous again')
        await runtime.process_next()
        await runtime.stop()
        self.assertFalse(self.dialogue._states)

    async def test_known_reply_delivery_failure_clears_confirmation_context(self):
        self.assistant([ASK])
        async def broken_sink(reply):
            raise OSError('synthetic delivery failure')
        runtime = CandidateRuntime(self.sessions, self.notifications, self.dialogue, broken_sink, clock=lambda: self.now)
        self.addAsyncCleanup(runtime.stop)
        route = SourceRoute('/synthetic/asr', self.context.session_id, self.context.device_id, self.context.tenant_id)
        runtime.install_route(route)
        await runtime.offer(route.topic, 'ambiguous')
        await runtime.process_next()
        self.assertEqual(runtime.delivery_failures, 1)
        self.assertFalse(self.dialogue._states)
        result = await self.speak('第二种')
        self.assertEqual(result['result']['code'], 'CLARIFY')
        self.assertEqual(self.count(), 0)


if __name__ == '__main__':
    unittest.main()
