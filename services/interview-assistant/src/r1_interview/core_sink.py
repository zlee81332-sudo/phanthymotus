"""Fixed authenticated Core event destination, validated TLS and no redirects."""
import json
import ssl
from urllib.parse import urlsplit

import aiohttp

from .input_bridge import CoreRejected


class CoreEventSink:
    def __init__(self, url, token, *, ca_file=None, test_http=False):
        parsed = urlsplit(url) if isinstance(url, str) else None
        if (parsed is None or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.hostname not in ('127.0.0.1', 'localhost', '::1')
                or parsed.path != '/api/event'
                or (parsed.scheme != 'https' and not (test_http and parsed.scheme == 'http'))
                or not isinstance(token, str) or not 16 <= len(token) <= 4096
                or any(ord(c) < 33 or ord(c) > 126 for c in token)):
            raise ValueError('invalid fixed Core event destination')
        self.url = url
        self._token = token
        self._ssl = ssl.create_default_context(cafile=ca_file)

    async def send(self, packet):
        timeout = aiohttp.ClientTimeout(total=5)
        # Do not inherit proxies for this loopback-only credentialed connection.
        async with aiohttp.ClientSession(timeout=timeout, trust_env=False) as session:
            async with session.post(self.url, json=packet,
                                    headers={'Authorization': 'Bearer ' + self._token},
                                    ssl=self._ssl, allow_redirects=False) as response:
                if response.status in (400, 401, 403, 404, 405, 413, 422, 429):
                    raise CoreRejected('CORE_REJECTED')
                if response.status != 200:
                    raise RuntimeError('CORE_RESULT_UNKNOWN')
                raw = await response.content.read(8193)
                if len(raw) > 8192:
                    raise RuntimeError('CORE_RESULT_UNKNOWN')
                try:
                    result = json.loads(raw)
                except (ValueError, UnicodeError):
                    raise RuntimeError('CORE_RESULT_UNKNOWN') from None
                if not isinstance(result, dict) or type(result.get('code')) is not int or result['code'] != 200:
                    raise RuntimeError('CORE_RESULT_UNKNOWN')
        # HTTP acceptance is event enqueue acceptance, never model/TTS completion.
