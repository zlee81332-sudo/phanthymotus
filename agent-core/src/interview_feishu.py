"""Opt-in Feishu private notices over the existing managed Channel credentials.

No general messaging tool, inbound command parser or Feishu identity verifier.
Configuration supplies realm/channel mappings, never candidate/model arguments.
"""
import asyncio
import json
import logging
import math
import re
from dataclasses import dataclass

from interview_management import check_runtime_database
from interview_notifications import Accepted, NotAccepted, NotificationService, storage_call

logger = logging.getLogger(__name__)


class NoticeUnavailable(Exception):
    """Locally refused before a message POST; no remote acceptance possible."""


class NoticeRejected(Exception):
    """Known Feishu rejection; raw provider text is deliberately not retained."""
    def __init__(self, *, retryable=False, retry_after_s=None):
        super().__init__('FEISHU_REJECTED')
        self.retryable = retryable
        self.retry_after_s = retry_after_s


# These codes explicitly reject a message; 230049 (being sent) is NOT included.
_AUTH = {99991661, 99991663, 99991668}
_RETRY = _AUTH | {99991400, 230020}
_PERMANENT = {99991672, 230001, 230002, 230006, 230013, 230025,
              230028, 230029, 230034, 230035, 230038, 230053}


def _retry_after(headers):
    # Treat the provider's limit as a lower bound; never retry earlier.
    values = []
    for key in ('Retry-After', 'x-ogw-ratelimit-reset'):
        try:
            value = float(headers.get(key, ''))
            if math.isfinite(value) and 0 <= value:
                values.append(value)
        except (ValueError, TypeError):
            pass
    return max(values) if values else None


async def send_private_notice(adapter, open_id, text, notification_id, *, expected_app_id=None):
    """Dedicated REST call; uses adapter's token cache, no automatic message retry."""
    if (not isinstance(open_id, str) or not re.fullmatch(r'ou_[A-Za-z0-9_-]{1,128}', open_id)
            or not isinstance(text, str) or not text or len(text) > 4000
            or not isinstance(notification_id, str) or not re.fullmatch(r'[a-f0-9]{32}', notification_id)):
        raise NoticeRejected()
    expected_app_id = expected_app_id or adapter.config.get('app_id')
    if (not adapter.is_running or adapter.platform != 'feishu'
            or adapter.config.get('app_id') != expected_app_id
            or adapter._domain != 'https://open.feishu.cn'):
        raise NoticeUnavailable()
    # This phase precedes the message POST. Even token failures cannot have sent it.
    try:
        provider = getattr(adapter, '_interview_tenant_token', None)
        token = await provider() if provider is not None else await adapter._tenant_token(allow_redirects=False)
        if not isinstance(token, str) or not token:
            raise ValueError('missing token')
    except asyncio.CancelledError:
        raise
    except Exception:
        raise NoticeUnavailable() from None
    if not adapter.is_running or adapter.config.get('app_id') != expected_app_id:
        raise NoticeUnavailable()
    import aiohttp
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15), trust_env=True) as session:
        async with session.post('https://open.feishu.cn/open-apis/im/v1/messages',
                                params={'receive_id_type': 'open_id'},
                                headers={'Authorization': 'Bearer ' + token}, allow_redirects=False,
                                json={'receive_id': open_id, 'msg_type': 'text',
                                      'content': json.dumps({'text': text}, ensure_ascii=False),
                                      'uuid': notification_id}) as response:
            body = await response.json(content_type=None)
            if not isinstance(body, dict) or type(body.get('code')) is not int:
                raise RuntimeError('FEISHU_UNCONFIRMED')
            code = body['code']
            if 200 <= response.status < 300 and code == 0:
                data = body.get('data')
                message_id = data.get('message_id') if isinstance(data, dict) else None
                if not isinstance(message_id, str) or not re.fullmatch(r'om_[A-Za-z0-9_-]{1,128}', message_id):
                    raise RuntimeError('FEISHU_UNCONFIRMED')
                return message_id
            # 5xx, redirects, unknown codes and "being sent" are ambiguous.
            if 400 <= response.status < 500 and code in _RETRY | _PERMANENT:
                if code in _AUTH:
                    adapter._token_expire = 0  # Next queued attempt obtains a fresh token.
                    if hasattr(adapter, '_interview_token_expire'):
                        adapter._interview_token_expire = 0
                raise NoticeRejected(retryable=code in _RETRY,
                                     retry_after_s=_retry_after(response.headers))
            raise RuntimeError('FEISHU_UNCONFIRMED')


@dataclass(frozen=True)
class ChannelRoute:
    tenant_id: str
    app_id: str
    channel_id: str


class FeishuNotificationAdapter:
    def __init__(self, routes, resolve, *, timeout_s=20):
        if type(timeout_s) not in (int, float) or not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError('invalid Feishu send timeout')
        self.routes = {(route.tenant_id, route.app_id): route.channel_id for route in routes}
        if not self.routes or len(self.routes) != len(routes):
            raise ValueError('duplicate or missing Feishu realm')
        self.resolve = resolve
        self.timeout_s = timeout_s

    async def send(self, delivery):
        channel_id = self.routes.get((delivery.tenant_id, delivery.app_id))
        if channel_id is None:
            raise NotAccepted()  # Never fall back to another app/channel.
        adapter = self.resolve(channel_id)
        if adapter is None or not adapter.is_running:
            raise NotAccepted(retryable=True)
        if (adapter.platform != 'feishu' or adapter.config.get('app_id') != delivery.app_id
                or adapter._domain != 'https://open.feishu.cn'):
            raise NotAccepted()
        try:
            message_id = await asyncio.wait_for(adapter.send_interview_notice(
                delivery.examiner_ref, delivery.text, delivery.notification_id,
                expected_app_id=delivery.app_id), self.timeout_s)
        except NoticeUnavailable:
            raise NotAccepted(retryable=True) from None
        except NoticeRejected as error:
            raise NotAccepted(retryable=error.retryable, retry_after_s=error.retry_after_s) from None
        return Accepted(message_id)


class NotificationWorker:
    def __init__(self, notifications, adapter, *, poll_interval_s=1):
        if (type(poll_interval_s) not in (int, float) or not math.isfinite(poll_interval_s)
                or not 0.05 <= poll_interval_s <= 60):
            raise ValueError('invalid notification poll interval')
        if adapter.timeout_s + 1 >= notifications.lease_s:
            raise ValueError('notification lease must exceed send timeout plus margin')
        self.notifications = notifications
        self.adapter = adapter
        self.poll_interval_s = poll_interval_s
        self.failures = 0
        self._task = None
        self._closed = False
        self._stop_lock = asyncio.Lock()

    def start(self):
        if self._closed:
            raise RuntimeError('notification worker closed')
        if self._task is not None:
            return
        async def run():
            while True:
                try:
                    claim = await storage_call(self.notifications.claim)
                    if claim is None:
                        await asyncio.sleep(self.poll_interval_s)
                    else:
                        await self.notifications.dispatch(claim, self.adapter)
                        await asyncio.sleep(0)
                except Exception as error:
                    self.failures += 1
                    logger.warning('Interview notification worker failed (%s); retrying', type(error).__name__)
                    await asyncio.sleep(self.poll_interval_s)
        self._task = asyncio.create_task(run(), name='interview-feishu-notifications')

    async def stop(self):
        async with self._stop_lock:
            self._closed = True
            if self._task is not None:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
                self._task = None


def from_config(settings, management, runtime, *, channel_configs, resolve):
    if settings is None:
        return None
    if not isinstance(settings, dict) or type(settings.get('enabled', False)) is not bool:
        raise ValueError('invalid interview Feishu configuration')
    if not settings.get('enabled', False):
        return None
    if set(settings) - {'enabled', 'routes', 'poll_interval_s', 'send_timeout_s'}:
        raise ValueError('invalid interview Feishu fields')
    if management is None and runtime is None:
        raise ValueError('Feishu notices require an enabled interview service')
    check_runtime_database(management, runtime)
    raw_routes = settings.get('routes')
    if not isinstance(raw_routes, list) or not 1 <= len(raw_routes) <= 128:
        raise ValueError('invalid interview Feishu routes')
    routes = []
    seen_channels = set()
    for item in raw_routes:
        if (not isinstance(item, dict) or set(item) != {'tenant_id', 'app_id', 'channel_id'}
                or any(not isinstance(v, str) or not v or len(v) > 256 for v in item.values())):
            raise ValueError('invalid interview Feishu route')
        matches = [c for c in channel_configs if c.get('id') == item['channel_id']]
        if (len(matches) != 1 or matches[0].get('platform') != 'feishu' or matches[0].get('enabled') is not True
                or matches[0].get('config', {}).get('app_id') != item['app_id']
                or (matches[0].get('config', {}).get('domain') or 'https://open.feishu.cn').rstrip('/') != 'https://open.feishu.cn'):
            raise ValueError('Feishu route must match an enabled managed channel/app')
        if item['channel_id'] in seen_channels:
            raise ValueError('Feishu channel may map to only one realm')
        seen_channels.add(item['channel_id'])
        routes.append(ChannelRoute(**item))
    notifications = runtime.notifications if runtime is not None else NotificationService(management.sessions)
    adapter = FeishuNotificationAdapter(routes, resolve, timeout_s=settings.get('send_timeout_s', 20))
    return NotificationWorker(notifications, adapter, poll_interval_s=settings.get('poll_interval_s', 1))
