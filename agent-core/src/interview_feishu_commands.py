"""Opt-in deterministic commands from the authenticated Feishu SDK ingress only.

Never register this handler as a candidate tool or expose raw events over HTTP.
The reserved namespace is consumed before generic Channel parsing/Agent routing.
"""
import asyncio
import hashlib
import json
import math
import re

from interview_examiner_roster import ExaminerRoster, RosterError
from interview_notifications import storage_call
from interview_session import SessionError


HELP = ('面试管理指令：\n面试 绑定 <一次性码>\n面试 建场 <助理机器人编号>\n'
        '面试 设时 <完整场次编号> <分钟数>\n面试 开始 <完整场次编号>\n'
        '面试 状态 <完整场次编号>\n面试 结束 <完整场次编号>\n面试 列表\n'
        '未开始的本人场次可用“结束”取消。绑定后仍需管理员授予设备权限。')
ERRORS = {
    'FORBIDDEN': '无权管理该设备或场次。',
    'EXAMINER_NOT_BOUND': '考官名册未绑定或已撤销，请联系管理员。',
    'NO_SESSION': '场次不存在。',
    'CONFLICT': '场次状态不允许此操作，或设备已有未结束场次，请查询状态。',
    'INVALID_DURATION': '时长超出允许范围。',
    'REQUEST_ID_CONFLICT': '同一消息的操作内容不一致，未执行新操作。',
    'INVALID_CODE': '绑定码无效或不属于本应用。',
    'CODE_USED': '绑定码已使用；如此前已绑定，请查询场次或联系管理员核对。',
    'CODE_EXPIRED': '绑定码已过期，请联系管理员换发。',
}
STATES = {'PENDING_BIND': '待设时', 'READY': '待开始', 'RUNNING': '进行中',
          'EXPIRED': '已到期', 'ENDED': '已结束'}


def parse_command(text):
    """Exact grammar, no model inference and no implicit latest-session selection."""
    parts = text.strip().split()
    if parts in (['面试'], ['面试', '帮助']):
        return 'HELP', {}, None
    if parts == ['面试', '列表']:
        return 'LIST', {}, None
    if len(parts) == 3 and parts[:2] == ['面试', '绑定'] and re.fullmatch(r'[A-Za-z0-9_-]{8,64}', parts[2]):
        return 'BIND_CODE', {'code': parts[2]}, None
    if len(parts) == 3 and parts[:2] == ['面试', '建场'] and re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', parts[2]):
        return 'CREATE', {'device_id': parts[2]}, None
    if len(parts) in (3, 4) and re.fullmatch(r'[a-f0-9]{32}', parts[2]):
        if len(parts) == 4 and parts[:2] == ['面试', '设时'] and re.fullmatch(r'[0-9]{1,4}', parts[3]):
            return 'CONFIGURE', {'duration_s': int(parts[3]) * 60}, parts[2]
        actions = {'开始': 'START', '结束': 'END', '状态': 'STATUS'}
        if len(parts) == 3 and parts[0] == '面试' and parts[1] in actions:
            return actions[parts[1]], {}, parts[2]
    raise ValueError('invalid command')


def describe(scene):
    remaining = f"；剩余 {scene['remaining_s']} 秒" if scene['state'] == 'RUNNING' else ''
    return (f"场次 {scene['session_id']}\n助理机器人 {scene['device_id']}\n"
            f"状态：{STATES.get(scene['state'], scene['state'])}{remaining}")


class FeishuCommands:
    def __init__(self, management, routes, *, timeout_s=20, max_pending=32):
        if management is None or not management.examiner_self_service:
            raise ValueError('Feishu commands require examiner self-service management')
        self.management = management
        self.routes = {r['channel_id']: dict(r) for r in routes}
        self.roster = ExaminerRoster(management.sessions.path, clock=management.sessions.clock)
        self.timeout_s = timeout_s
        self.max_pending = max_pending
        self._tasks = set()
        self._closed = False
        self.failures = 0
        self.dropped = 0

    def _execute(self, route, raw, text):
        now = self.management.sessions.clock()
        try:
            occurred = float(raw.get('create_time', '')) / 1000
        except (ValueError, TypeError, OverflowError):
            return None
        if (raw.get('app_id') != route['app_id'] or raw.get('tenant_id') != route['tenant_id']
                or raw.get('event_type') != 'im.message.receive_v1'
                or not isinstance(raw.get('sender_tenant'), str) or not 1 <= len(raw['sender_tenant']) <= 256
                or not math.isfinite(occurred) or not now - 300 <= occurred <= now + 30
                or not isinstance(raw.get('message_id'), str)
                or not re.fullmatch(r'om_[A-Za-z0-9_-]{1,200}', raw['message_id'])
                or not isinstance(raw.get('sender_open_id'), str)
                or not re.fullmatch(r'ou_[A-Za-z0-9_-]{1,128}', raw['sender_open_id'])):
            return None
        try:
            action, arguments, sid = parse_command(text)
        except ValueError:
            return '无法识别管理指令。发送“面试 帮助”查看格式。'
        if action == 'BIND_CODE':
            try:
                self.roster.redeem(arguments['code'], route['app_id'], raw['sender_open_id'],
                                   raw['sender_tenant'], raw['sender_tenant'] != route['tenant_id'])
                return '飞书考官身份绑定成功。管理设备权限仍由管理员配置；发送“面试 帮助”查看指令。'
            except RosterError as error:
                return ERRORS.get(str(error), '无法完成绑定，请联系管理员。')
        principals = [p for p in self.management.registry._by_id.values()
                      if p.role == 'examiner' and p.tenant_id == route['tenant_id']
                      and p.app_id == route['app_id'] and p.examiner_ref == raw['sender_open_id']]
        if len(principals) != 1:
            return '该飞书账号尚未获得唯一的考官管理授权，请联系管理员。'
        principal = principals[0]
        # Stable across restarts and duplicate SDK deliveries, with no raw text/code stored.
        key = 'feishu-' + hashlib.sha256(json.dumps(
            [route['app_id'], raw['message_id']],
            separators=(',', ':')).encode()).hexdigest()
        try:
            if action == 'HELP':
                return HELP + '\n已授权助理机器人：' + '、'.join(sorted(principal.devices))
            if action == 'LIST':
                scenes = self.management.list_sessions(principal)
                return '\n\n'.join(describe(s) for s in scenes[:10]) or '暂无本人场次。'
            if action == 'STATUS':
                return describe(self.management.status(principal, sid))
            result = self.management.command(principal, action, arguments, key, sid)
            return ('已核对重复消息，未重复执行。\n' if result['replayed'] else '操作完成。\n') + describe(result['session'])
        except SessionError as error:
            return ERRORS.get(str(error), '操作未完成，请查询状态或联系管理员。')

    async def handle(self, adapter, raw):
        route = self.routes.get(adapter.channel_id)
        if route is None or raw.get('message_type') != 'text':
            return False
        try:
            content = json.loads(raw.get('content', ''))
            text = content.get('text') if isinstance(content, dict) else None
        except (ValueError, TypeError):
            return False
        if not isinstance(text, str) or not re.match(r'^\s*面试(?:\s|$)', text):
            return False
        # Once reserved, every failure is consumed. Never fall through to a general Agent.
        if (self._closed or len(self._tasks) >= self.max_pending or len(text) > 512
                or raw.get('sender_type') != 'user' or raw.get('chat_type') != 'p2p'
                or adapter.platform != 'feishu' or adapter.config.get('app_id') != route['app_id']
                or (adapter.config.get('domain') or 'https://open.feishu.cn').rstrip('/') != 'https://open.feishu.cn'):
            self.dropped += 1
            return True
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            reply = await storage_call(self._execute, route, raw, text)
            if reply:
                reply_id = hashlib.sha256((route['app_id'] + ':' + raw['message_id']).encode()).hexdigest()[:32]
                # A reply failure cannot undo/re-execute a committed management command.
                await asyncio.wait_for(adapter.send_interview_notice(
                    raw['sender_open_id'], reply, reply_id, expected_app_id=route['app_id']), self.timeout_s)
        except Exception:
            self.failures += 1  # No provider error, raw command, binding code or credential in logs.
        finally:
            self._tasks.discard(task)
        return True

    async def stop(self):
        self._closed = True
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)


def from_config(settings, management, *, channel_configs):
    if settings is None:
        return None
    if not isinstance(settings, dict) or type(settings.get('enabled', False)) is not bool:
        raise ValueError('invalid interview Feishu command configuration')
    if not settings.get('enabled', False):
        return None
    if set(settings) - {'enabled', 'routes'}:
        raise ValueError('invalid interview Feishu command fields')
    routes = settings.get('routes')
    if not isinstance(routes, list) or not 1 <= len(routes) <= 128:
        raise ValueError('invalid interview Feishu command routes')
    seen = set()
    for route in routes:
        if (not isinstance(route, dict) or set(route) != {'channel_id', 'tenant_id', 'app_id'}
                or any(not isinstance(v, str) or not 1 <= len(v) <= 256 for v in route.values())
                or route['channel_id'] in seen):
            raise ValueError('invalid interview Feishu command route')
        channels = [c for c in channel_configs if c.get('id') == route['channel_id']]
        if (len(channels) != 1 or channels[0].get('platform') != 'feishu'
                or channels[0].get('enabled') is not True
                or channels[0].get('config', {}).get('app_id') != route['app_id']
                or (channels[0].get('config', {}).get('domain') or 'https://open.feishu.cn').rstrip('/') != 'https://open.feishu.cn'):
            raise ValueError('Feishu commands require an enabled matching managed channel')
        seen.add(route['channel_id'])
    return FeishuCommands(management, routes)
