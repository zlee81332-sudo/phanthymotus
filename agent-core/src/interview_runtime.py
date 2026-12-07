"""Opt-in candidate DDS ingress, isolated from collector and the shared Agent.

Only actual topic callbacks call offer(); an HTTP event's source/payload cannot
create this provenance. DDS publisher trust still depends on deployment network
isolation. Configuration and route changes belong to trusted deployment code.
"""

import asyncio
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
import time
import uuid

from interview_notifications import InterviewContext, NotificationService
from interview_dialogue import DialogueAssistant
from interview_session import SessionError, SessionStore
from interview_text import ModelError, ToolChoice
from interview_tools import CandidateTools, CandidateTurn, error_result
from model_privacy import without_model_content_logging


@dataclass(frozen=True)
class SourceRoute:
    topic: str
    session_id: str
    device_id: str
    tenant_id: str


@dataclass(frozen=True)
class DeviceRoute:
    """Stable, deployment-owned source; session is resolved from durable state."""
    topic: str
    device_id: str
    tenant_id: str
    app_id: str


@dataclass(frozen=True)
class _Input:
    route: SourceRoute
    event_id: str
    text: str = field(repr=False)
    received_at: float = 0


class MotusIntentModel:
    def __init__(self, call, *, timeout_s=30):
        self.call = call
        self.timeout_s = timeout_s

    async def choose(self, text, instruction, tools):
        # Reuse decision_core's configured client and usage accounting, but do
        # not retain candidate transcripts in request/response debug logs.
        with without_model_content_logging():
            cancel_event = asyncio.Event()
            request = asyncio.create_task(self.call(
                message_list=[{'role': 'system', 'content': instruction}, {'role': 'user', 'content': text}],
                tool_list=tools, cancel_event=cancel_event, caller_info={'agent_type': 'interview_candidate'}))

            async def cancel_request():
                # client.call races child requests; signal its supported cancel
                # path before cancelling the parent so those children are stopped.
                cancel_event.set()
                try:
                    await asyncio.wait_for(request, 0.5)
                except (Exception, asyncio.CancelledError):
                    pass

            try:
                message = await asyncio.wait_for(asyncio.shield(request), self.timeout_s)
            except asyncio.TimeoutError:
                await cancel_request()
                raise
            except asyncio.CancelledError:
                await cancel_request()
                raise
        try:
            calls = message.get('tool_calls', [])
            if len(calls) != 1:
                return ToolChoice('interview_clarify', {})
            function = calls[0]['function']
            arguments = json.loads(function['arguments'])
            if not isinstance(function['name'], str) or not isinstance(arguments, dict):
                raise ValueError
            return ToolChoice(function['name'], arguments)
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ModelError('INVALID_RESPONSE') from None


class CandidateRuntime:
    def __init__(self, sessions, notifications, assistant, sink, *, queue_size=32,
                 max_input_age_s=30, min_confidence=0.6, clock=time.monotonic,
                 is_active=lambda: True):
        if type(queue_size) is not int or not 1 <= queue_size <= 1024:
            raise ValueError('invalid candidate queue size')
        if type(max_input_age_s) not in (int, float) or not math.isfinite(max_input_age_s) or max_input_age_s <= 0:
            raise ValueError('invalid candidate input age')
        if type(min_confidence) not in (int, float) or not 0 <= min_confidence <= 1:
            raise ValueError('invalid candidate confidence')
        self.sessions = sessions
        self.notifications = notifications
        self.assistant = assistant
        self.sink = sink
        self.clock = clock
        self.max_input_age_s = max_input_age_s
        self.min_confidence = min_confidence
        self.is_active = is_active
        self._queue = asyncio.Queue(maxsize=queue_size)
        self._routes = {}
        self._devices = {}
        with sessions._transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS interview_reserved_topics (topic TEXT PRIMARY KEY)')
            self._reserved = {row['topic'] for row in db.execute('SELECT topic FROM interview_reserved_topics')}
        self._worker = None
        self._closed = False
        self.delivery_failures = 0

    def install_route(self, route):
        """Trusted deployment operation; never an Agent or candidate tool."""
        if not isinstance(route, SourceRoute):
            raise ValueError('invalid candidate route')
        if (not isinstance(route.topic, str) or not route.topic.startswith('/') or len(route.topic) > 256
                or any(not isinstance(value, str) or not value for value in
                       (route.session_id, route.device_id, route.tenant_id))):
            raise ValueError('invalid candidate route')
        with self.sessions._transaction() as db:
            row = self.sessions._get(db, route.session_id)
            if row['device_id'] != route.device_id or row['tenant_id'] != route.tenant_id:
                raise SessionError('FORBIDDEN')
            db.execute('INSERT OR IGNORE INTO interview_reserved_topics VALUES (?)', (route.topic,))
        self._devices.pop(route.topic, None)
        previous = self._routes.get(route.topic)
        if previous is not None:
            self._forget(previous)
        # Always create a new identity so remove/reinstall invalidates in-flight inputs.
        self._routes[route.topic] = SourceRoute(route.topic, route.session_id, route.device_id, route.tenant_id)
        self._reserved.add(route.topic)

    def install_device_route(self, route):
        if (not isinstance(route, DeviceRoute)
                or not isinstance(route.topic, str) or not route.topic.startswith('/') or len(route.topic) > 256
                or any(not isinstance(value, str) or not value or len(value) > 256
                       for value in (route.device_id, route.tenant_id, route.app_id))):
            raise ValueError('invalid interview device route')
        self.remove_route(route.topic)
        with self.sessions._transaction() as db:
            db.execute('INSERT OR IGNORE INTO interview_reserved_topics VALUES (?)', (route.topic,))
        self._reserved.add(route.topic)
        self._devices[route.topic] = route

    def _resolve(self, topic):
        slot = self._devices.get(topic)
        if slot is None:
            return self._routes.get(topic)
        # Resolve the latest scene for the physical device BEFORE checking realm.
        # A device moved to another tenant/app must never expose its older scene.
        with self.sessions._transaction() as db:
            row = db.execute('SELECT * FROM interview_sessions WHERE device_id=? ORDER BY rowid DESC LIMIT 1',
                             (slot.device_id,)).fetchone()
        previous = self._routes.get(topic)
        session_id = (row['session_id'] if row is not None
                      and row['tenant_id'] == slot.tenant_id and row['app_id'] == slot.app_id else None)
        if previous is not None and previous.session_id == session_id:
            return previous
        if previous is not None:
            self._forget(previous)
            self._routes.pop(topic, None)
        if session_id is not None:
            self._routes[topic] = SourceRoute(topic, session_id, slot.device_id, slot.tenant_id)
        return self._routes.get(topic)

    @property
    def topics(self):
        return tuple(sorted(self._reserved))

    def remove_route(self, topic):
        self._devices.pop(topic, None)
        previous = self._routes.pop(topic, None)
        if previous is not None:
            self._forget(previous)
        # Do not fall back to unrestricted tools for a formerly reserved source.

    def _forget(self, route):
        forget = getattr(self.assistant, 'forget', None)
        if forget is not None:
            forget(InterviewContext(route.session_id, route.device_id, route.tenant_id))

    async def _publish(self, route, event_id, result):
        payload = {'event_id': event_id, **result}
        if route is not None:
            payload.update(device_id=route.device_id, session_id=route.session_id)
        try:
            await asyncio.wait_for(self.sink({'type': 'interview_reply', 'payload': payload}), 3)
            return True
        except Exception:
            self.delivery_failures += 1
            return False

    def _text(self, raw):
        if not isinstance(raw, str) or len(raw) > 16384:
            raise SessionError('INVALID_INPUT')
        text = raw
        if raw.lstrip().startswith(('{', '[')):
            try:
                data = json.loads(raw)
            except ValueError:
                raise SessionError('INVALID_INPUT') from None
            if not isinstance(data, dict):
                raise SessionError('INVALID_INPUT')
            if data.get('background') or data.get('is_final') is False or data.get('final') is False:
                return None
            confidence = data.get('confidence', 1)
            if (type(confidence) not in (int, float) or not math.isfinite(confidence)
                    or not self.min_confidence <= confidence <= 1):
                raise SessionError('LOW_CONFIDENCE')
            text = data.get('text')
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise SessionError('INVALID_INPUT')
        return text.strip()

    async def offer(self, topic, raw):
        """Called by the actual DDS callback. True means consumed, even if rejected."""
        if topic not in self._reserved:
            return False
        route = self._resolve(topic)
        event_id = uuid.uuid4().hex
        if not self.is_active():
            return True  # Same project-running gate as the ordinary collector.
        if route is None or self._closed:
            await self._publish(route, event_id, error_result('ROUTE_UNAVAILABLE'))
            return True
        try:
            text = self._text(raw)
        except SessionError:
            await self._publish(route, event_id, {'ok': False, 'code': 'CLARIFY',
                                                 'message': '没有听清，请再说一次您需要什么。'})
            return True
        if text is None:
            return True
        try:
            self._queue.put_nowait(_Input(route, event_id, text, self.clock()))
        except asyncio.QueueFull:
            await self._publish(route, event_id, error_result('INPUT_QUEUE_FULL'))
        return True

    def _guard(self, incoming):
        if not self.is_active():
            raise SessionError('PROJECT_STOPPED')
        if self._closed or self._resolve(incoming.route.topic) is not incoming.route:
            raise SessionError('ROUTE_CHANGED')
        age = self.clock() - incoming.received_at
        if not 0 <= age <= self.max_input_age_s:
            raise SessionError('STALE_INPUT')

    async def process_next(self):
        incoming = await self._queue.get()
        try:
            try:
                self._guard(incoming)
                route = incoming.route
                turn = CandidateTurn(InterviewContext(route.session_id, route.device_id, route.tenant_id),
                                     incoming.event_id)
                tools = CandidateTools(self.sessions, self.notifications, turn,
                                       execution_guard=lambda: self._guard(incoming))
                answer = await self.assistant.handle(incoming.text, tools)
                self._guard(incoming)
                result = answer['result']
            except SessionError as error:
                result = error_result(str(error))
            except Exception:
                result = error_result('SERVICE_UNAVAILABLE')
            delivered = await self._publish(incoming.route, incoming.event_id, result)
            if not delivered:
                self._forget(incoming.route)
        finally:
            self._queue.task_done()

    def start(self):
        if self._closed:
            raise RuntimeError('candidate runtime closed')
        if self._worker is None:
            async def run():
                while True:
                    await self.process_next()
            self._worker = asyncio.create_task(run())

    async def stop(self):
        self._closed = True
        if self._worker is not None:
            self._worker.cancel()
            try:
                await self._worker
            except asyncio.CancelledError:
                pass
            self._worker = None
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
        clear = getattr(self.assistant, 'clear', None)
        if clear is not None:
            clear()


def from_config(settings, skills, *, llm_call, sink, is_active=lambda: True):
    """Disabled by default; invalid enabled configuration fails closed at startup."""
    if settings is None:
        return None
    if not isinstance(settings, dict) or type(settings.get('enabled', False)) is not bool:
        raise ValueError('invalid interview enabled flag')
    if not settings.get('enabled', False):
        return None
    db_path = settings.get('db_path')
    routes = settings.get('routes')
    if not isinstance(db_path, str) or not db_path or not isinstance(routes, list) or not routes:
        raise ValueError('interview enabled without database or routes')
    skill = next((s for s in skills if s.get('slug') == 'r1_interview_assistant' and s.get('active')), None)
    if skill is None or not isinstance(skill.get('instruction'), str) or not skill['instruction'].strip():
        raise ValueError('interview skill is not installed and active')
    timeout = settings.get('model_timeout_s', 30)
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('invalid interview model timeout')
    sessions = SessionStore(Path(db_path))
    runtime = CandidateRuntime(sessions, NotificationService(sessions),
                               DialogueAssistant(MotusIntentModel(llm_call, timeout_s=timeout), skill['instruction'],
                                                 ttl_s=settings.get('clarification_ttl_s', 90)),
                               sink, queue_size=settings.get('queue_size', 32),
                               max_input_age_s=settings.get('max_input_age_s', 30),
                               min_confidence=settings.get('min_confidence', 0.6), is_active=is_active)
    seen = set()
    for item in routes:
        if not isinstance(item, dict):
            raise ValueError('invalid interview route configuration')
        if set(item) == {'topic', 'device_id', 'tenant_id', 'app_id'}:
            route = DeviceRoute(**item)
        elif set(item) == {'topic', 'session_id', 'device_id', 'tenant_id'}:
            route = SourceRoute(**item)  # Existing explicit-session deployments remain supported.
        else:
            raise ValueError('invalid interview route configuration')
        if route.topic in seen:
            raise ValueError('duplicate interview topic')
        if isinstance(route, DeviceRoute):
            runtime.install_device_route(route)
        else:
            runtime.install_route(route)
        seen.add(route.topic)
    return runtime
