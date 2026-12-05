"""Bounded, in-memory clarification state, scoped to a trusted interview context.

No raw utterances, recordings or model prose are stored. The only conversation
state is the pending fixed question plus a small event/decision replay cache.
"""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import hashlib
import math
import re
import time

from interview_session import SessionError
from interview_text import TextAssistant, ToolChoice
from interview_tools import CandidateTools, PARAMETERS, error_result


@dataclass
class _State:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    pending_until: float = 0
    touched_at: float = 0
    valid: bool = True
    decisions: OrderedDict = field(default_factory=OrderedDict, repr=False)


class DialogueAssistant:
    def __init__(self, model, instruction, *, ttl_s=90, max_sessions=128,
                 max_events=8, clock=time.monotonic):
        if type(ttl_s) not in (int, float) or not math.isfinite(ttl_s) or ttl_s <= 0:
            raise ValueError('invalid clarification TTL')
        if any(type(value) is not int or value <= 0 for value in (max_sessions, max_events)):
            raise ValueError('invalid clarification bounds')
        self.model = model
        self.instruction = instruction
        self.ttl_s = ttl_s
        self.max_sessions = max_sessions
        self.max_events = max_events
        self.clock = clock
        self._states = OrderedDict()

    @staticmethod
    def _key(context):
        return context.tenant_id, context.device_id, context.session_id

    def forget(self, context):
        state = self._states.pop(self._key(context), None)
        if state is not None:
            state.valid = False

    def clear(self):
        for state in self._states.values():
            state.valid = False
        self._states.clear()

    def _state(self, key):
        now = self.clock()
        for existing, state in list(self._states.items()):
            if not state.lock.locked() and now - state.touched_at >= self.ttl_s:
                state.valid = False
                del self._states[existing]
        if key in self._states:
            self._states.move_to_end(key)
            return self._states[key]
        while len(self._states) >= self.max_sessions:
            removable = next((k for k, state in self._states.items() if not state.lock.locked()), None)
            if removable is None:
                raise SessionError('DIALOGUE_BUSY')
            self._states.pop(removable).valid = False
        state = _State(touched_at=now)
        self._states[key] = state
        return state

    async def handle(self, text, tools):
        try:
            context = tools._context()
            if tools.execution_guard is not None:
                tools.execution_guard()
            with tools.sessions._transaction() as db:
                row = tools.notifications._scoped(db, context)
                session = tools.sessions._expire(db, row, tools.sessions.clock())
            state = self._state(self._key(context))
        except SessionError as error:
            return {'tool': None, 'arguments': {}, 'result': error_result(str(error))}
        async with state.lock:
            if session['state'] in ('EXPIRED', 'ENDED'):
                state.pending_until = 0
            now = self.clock()
            pending_until = state.pending_until
            pending = now < pending_until

            def guard():
                if tools.execution_guard is not None:
                    tools.execution_guard()
                if not state.valid:
                    raise SessionError('DIALOGUE_CHANGED')
                if pending and self.clock() >= pending_until:
                    raise SessionError('CLARIFICATION_EXPIRED')

            scoped = CandidateTools(tools.sessions, tools.notifications, tools.turn, execution_guard=guard)
            valid_text = isinstance(text, str) and bool(text.strip()) and len(text) <= 4000
            fingerprint = hashlib.sha256(text.encode()).hexdigest() if valid_text else None
            event_id = tools.turn.event_id
            previous = state.decisions.get(event_id)
            if previous is not None:
                if previous[0] != fingerprint:
                    return {'tool': None, 'arguments': {}, 'result': error_result('EVENT_REPLAY_MISMATCH')}
                choice = previous[1]
                return {'tool': choice.name, 'arguments': dict(choice.arguments),
                        'result': await scoped.dispatch(choice.name, dict(choice.arguments)), 'replayed': True}

            normalized = text.strip().strip('。！？!?，,. ') if valid_text else ''
            bare_yes = normalized in {'是', '是的', '对', '对的', '好', '好的', '嗯', '确认', '可以'}
            bare_choice = bool(re.fullmatch(r'(?:第?[一二三123](?:个|种|项)?|选[一二三123])', normalized))
            if not valid_text or bare_yes or (bare_choice and not pending):
                choice = ToolChoice('interview_clarify', {'mode': 'ASK'})
                answer = {'tool': choice.name, 'arguments': choice.arguments,
                          'result': await scoped.dispatch(choice.name, choice.arguments)}
            else:
                instruction = self.instruction
                if pending:
                    instruction += ('\n\n可信运行时的本场澄清上下文：助理上一轮询问了三个选项，'
                                    '顺序是1查询剩余时间、2请求本场考官帮助HELP、3申请验收REVIEW。'
                                    '本轮可以在此上下文中理解“第二种”等明确选项。'
                                    '仅回答“是的”不能确定选项，仍须澄清。否定或拒绝用DISMISS结束本次确认。')
                answer = await TextAssistant(self.model, instruction).handle(text, scoped)
            result = answer['result']
            state.touched_at = self.clock()
            state.pending_until = (self.clock() + self.ttl_s
                                   if valid_text and state.valid and result.get('code') == 'CLARIFY' else 0)
            name, arguments = answer.get('tool'), answer.get('arguments')
            if (valid_text and state.valid and isinstance(name, str) and name in PARAMETERS and isinstance(arguments, dict)
                    and result.get('code') not in ('INVALID_ARGUMENTS', 'TOOL_NOT_ALLOWED')):
                # Cache validated choices, not messages or utterances. Replays
                # execute the same idempotent service call and read fresh state.
                if name != 'notification_status' or not arguments.get('notification_id') or re.fullmatch(r'[a-f0-9]{32}', arguments['notification_id']):
                    state.decisions[event_id] = (fingerprint, ToolChoice(name, dict(arguments)))
                    while len(state.decisions) > self.max_events:
                        state.decisions.popitem(last=False)
            return {**answer, 'clarification_context_used': pending}
