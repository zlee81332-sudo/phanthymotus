"""Candidate-only tool gateway, bound to one trusted input event.

No global registration: the caller constructs a fresh gateway for each turn.
Never derive CandidateTurn from model arguments or candidate message text.
"""

import copy
import hashlib
import typing
from dataclasses import dataclass

from .interview_notifications import InterviewContext, NotificationService
from .interview_session import SessionError, SessionStore


@dataclass(frozen=True)
class CandidateTurn:
    context: InterviewContext
    event_id: str


PARAMETERS = {
    'interview_status': {},
    'notify_examiner': {'kind': {'type': 'string', 'enum': ['HELP', 'REVIEW']}},
    'notification_status': {'notification_id': {'type': 'string', 'maxLength': 128}},
    'interview_guidance': {'topic': {'type': 'string', 'enum': ['START', 'DURATION', 'END', 'EXTEND', 'PAUSE', 'BIND']}},
    'interview_clarify': {'mode': {'type': 'string', 'enum': ['ASK', 'DISMISS']}},
}


def error_result(code):
    message = {
        'NO_SESSION': '当前没有可用的面试场次，请联系现场工作人员。',
        'NOT_RUNNING': '本场考试尚未开始或已经结束，当前不能提交通知。',
        'NO_BINDING': '本场考官尚未完成绑定，请联系现场工作人员。',
        'NO_NOTIFICATION': '本场还没有找到对应的通知记录。',
        'INVALID_NOTIFICATION_TYPE': '请说明是请求考官帮助，还是申请验收。',
        'MODEL_UNAVAILABLE': '暂时无法识别这句话，请稍后重试或联系现场工作人员。',
    }.get(code, '当前操作未完成，请重试或联系现场工作人员。')
    return {'ok': False, 'code': code, 'message': message}


class CandidateTools:
    def __init__(self, sessions: SessionStore, notifications: NotificationService,
                 turn: CandidateTurn | None, *, execution_guard: typing.Callable[[], None] | None = None):
        self.sessions = sessions
        self.notifications = notifications
        self.turn = turn
        self.execution_guard = execution_guard

    def _context(self):
        if (not isinstance(self.turn, CandidateTurn)
                or not isinstance(self.turn.context, InterviewContext)
                or not isinstance(self.turn.event_id, str) or not self.turn.event_id):
            raise SessionError('INVALID_CONTEXT')
        for value in (self.turn.context.session_id, self.turn.context.device_id, self.turn.context.tenant_id):
            if not isinstance(value, str) or not value:
                raise SessionError('INVALID_CONTEXT')
        return self.turn.context

    def named_functions(self):
        """Compatible with Motus _build_system_tools; register only in a restricted turn."""
        return [(name, getattr(self, name)) for name in PARAMETERS]

    def schemas(self):
        tools = []
        for name, function in self.named_functions():
            required = [] if name in ('notification_status', 'interview_clarify') else list(PARAMETERS[name])
            tools.append({'type': 'function', 'function': {
                'name': name, 'description': function.__doc__ or '',
                'parameters': {'type': 'object', 'properties': copy.deepcopy(PARAMETERS[name]),
                               'required': required, 'additionalProperties': False}}})
        return tools

    async def dispatch(self, name: str, arguments: dict):
        if not isinstance(name, str) or name not in PARAMETERS:
            return error_result('TOOL_NOT_ALLOWED')
        properties = PARAMETERS[name]
        required = set() if name in ('notification_status', 'interview_clarify') else set(properties)
        if (not isinstance(arguments, dict) or set(arguments) - set(properties)
                or not required <= set(arguments)):
            return error_result('INVALID_ARGUMENTS')
        for key, value in arguments.items():
            specification = properties[key]
            if (not isinstance(value, str) or len(value) > specification.get('maxLength', 128)
                    or ('enum' in specification and value not in specification['enum'])):
                return error_result('INVALID_ARGUMENTS')
        try:
            if self.execution_guard is not None:
                self.execution_guard()
            return await getattr(self, name)(**arguments)
        except SessionError as error:
            return error_result(str(error))
        except Exception:
            # Exception text may contain paths, recipients or provider diagnostics.
            return error_result('SERVICE_UNAVAILABLE')

    async def interview_status(self):
        """查询本场考试状态和剩余时间；涉及时间必须查询，不得估算。"""
        context = self._context()
        with self.sessions._transaction() as db:
            self.notifications._scoped(db, context)
        state = self.sessions.status(context.session_id)
        remaining = state['remaining_s']
        if state['state'] == 'RUNNING':
            minutes, seconds = divmod(remaining, 60)
            message = f'本场考试还剩{minutes}分{seconds}秒。'
        elif state['state'] in ('READY', 'PENDING_BIND'):
            message = '本场考试尚未开始，请等待考官确认。'
        else:
            message = '本场考试已结束，剩余时间为零。'
        return {'ok': True, 'state': state['state'], 'remaining_s': remaining, 'message': message}

    async def notify_examiner(self, kind: typing.Annotated[str, 'HELP 表示求助；REVIEW 表示申请验收']):
        """只在考生明确请求时通知本场考官；申请验收不停止计时。"""
        context = self._context()
        request_id = hashlib.sha256(self.turn.event_id.encode()).hexdigest()
        result = self.notifications.submit(context, kind, request_id)
        return {'ok': True, **result, 'message': self.notifications.feedback(result)}

    async def notification_status(self, notification_id: typing.Annotated[str, '通知 ID；留空查询本场最近一次通知'] = ''):
        """查询本场通知结果；平台受理不等于考官已读。"""
        context = self._context()
        if not notification_id:
            with self.sessions._transaction() as db:
                self.notifications._scoped(db, context)
                row = db.execute('''SELECT notification_id FROM interview_notifications
                    WHERE session_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1''',
                                 (context.session_id,)).fetchone()
                if row is None:
                    raise SessionError('NO_NOTIFICATION')
                notification_id = row['notification_id']
        result = self.notifications.status(context, notification_id)
        return {'ok': True, **result, 'message': self.notifications.feedback(result)}

    async def interview_guidance(self, topic: typing.Annotated[str, 'START、DURATION、END、EXTEND、PAUSE 或 BIND']):
        """说明可信管理入口；语音自报考官身份不能开始、设时、结束或修改考试。"""
        message = {
            'START': '请考官在可信管理入口确认开始；口头指令不会开始计时。',
            'DURATION': '请考官在可信管理入口确认考试时长；口头指令不会修改时长。',
            'END': '请考官在可信管理入口结束本场考试；口头自报身份不能结束考试。',
            'EXTEND': '当前版本不支持延长考试时间，请联系考官按现场流程处理。',
            'PAUSE': '当前版本不支持暂停考试，计时会继续，请联系考官。',
            'BIND': '请授权人员提供本场绑定凭据，由考官通过可信入口完成绑定。',
        }[topic]
        return {'ok': True, 'topic': topic, 'message': message}

    async def interview_clarify(self, mode: typing.Annotated[str, 'ASK 询问三种需求；DISMISS 表示本次不提交新请求'] = 'ASK'):
        """意图不明时 ASK；明确表示先不通知或不再求助时 DISMISS。都不发送通知。"""
        if mode == 'DISMISS':
            return {'ok': True, 'code': 'DISMISSED', 'message': '好的，本次不再提交新的求助或验收申请。'}
        return {'ok': True, 'code': 'CLARIFY',
                'message': '请确认：您是想查询剩余时间、请本场考官帮助，还是申请验收？'}
