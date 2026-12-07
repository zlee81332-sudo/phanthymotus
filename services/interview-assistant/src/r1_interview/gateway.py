"""Fixed-scope public candidate operations; operator methods are never exported."""
import asyncio

from .interview_notifications import NotificationService, storage_call
from .interview_session import SessionError
from .interview_tools import CandidateTools
from .turns import TurnAuthority


class CandidateGateway:
    def __init__(self, sessions, scope, *, offline_queue=False):
        if type(offline_queue) is not bool:
            raise ValueError('invalid offline queue flag')
        self.sessions = sessions
        self.scope = scope
        self.notifications = NotificationService(sessions)
        self.authority = TurnAuthority(sessions, scope)
        self.offline_queue = offline_queue
        self.input_runtime = None
        self._slots = asyncio.Semaphore(16)

    def info(self):
        result = {'type': 'interview_assistant', 'device_id': self.scope.device_id,
                'topic_in': [], 'topic_out': [], 'trusted_ingress_connected': False,
                'notification_transport_connected': False,
                'notification_mode': 'offline_queue' if self.offline_queue else 'disabled',
                'message': '独立工具原型；输入默认关闭，管理与通知发送尚未接入。'}
        if self.input_runtime is not None:
            result.update(self.input_runtime.info())
            result['topic_in'] = [{'topic': self.scope.source_id, 'format': 'data/json'}]
        return result

    async def call(self, arguments):
        # Trace/instance fields are platform metadata, not input provenance or authority.
        if (not isinstance(arguments, dict) or set(arguments) - {'action', 'turn_token', 'kind', '_trace_id', 'instance_id'}
                or any(not isinstance(arguments[k], str) or len(arguments[k]) > 256
                       for k in ('_trace_id', 'instance_id') if k in arguments)):
            return self.error('INVALID_ARGUMENTS')
        action = arguments.get('action')
        if action == 'info':
            return self.error('INVALID_ARGUMENTS') if set(arguments) & {'turn_token', 'kind'} else self.info()
        if action not in ('status', 'notify', 'notification_status'):
            return self.error('TOOL_NOT_ALLOWED')
        if (not isinstance(arguments.get('turn_token'), str)
                or (action != 'notify' and 'kind' in arguments)
                or (action == 'notify' and arguments.get('kind') not in ('HELP', 'REVIEW'))):
            return self.error('INVALID_ARGUMENTS')
        # All SQLite and synchronous candidate tools run outside the aiohttp loop.
        async with self._slots:
            return await storage_call(self._call, arguments)

    def _call(self, arguments):
        try:
            turn = self.authority.verify(arguments['turn_token'])
            if arguments['action'] == 'notify':
                if not self.offline_queue:
                    raise SessionError('NOTIFICATION_NOT_CONNECTED')
                self.authority.decide(turn, arguments['kind'])
            tools = CandidateTools(self.sessions, self.notifications, turn,
                                   execution_guard=lambda: self.authority.verify(arguments['turn_token']))
            mapping = {'status': ('interview_status', {}),
                       'notify': ('notify_examiner', {'kind': arguments.get('kind')}),
                       'notification_status': ('notification_status', {})}
            name, args = mapping[arguments['action']]
            result = asyncio.run(tools.dispatch(name, args))
            if self.offline_queue and arguments['action'] in ('notify', 'notification_status') and result.get('ok'):
                result['message'] = '离线测试：' + result['message'] + '尚未连接真实发送。'
            return result
        except SessionError as error:
            return self.error(str(error))
        except Exception:
            return self.error('SERVICE_UNAVAILABLE')

    @staticmethod
    def error(code):
        messages = {'INVALID_TURN': '输入凭据无效，未执行操作。',
                    'STALE_INPUT': '输入已过期或场次已变化，请重新发起请求。',
                    'NOTIFICATION_NOT_CONNECTED': '本场考官通知尚未接通，请联系现场工作人员。',
                    'TURN_ALREADY_USED': '本次输入已选择另一种通知，不会重复发送。'}
        return {'ok': False, 'code': code, 'message': messages.get(code, '当前操作不可用，未执行请求。')}
