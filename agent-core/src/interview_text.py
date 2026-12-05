"""Single-turn model routing harness for candidate tools, not a full Agent loop.

Only one validated tool call may execute per input. Model-generated prose is
never treated as evidence of an action; all displayed replies come from tools.
The HTTP client is for development evaluation and does not replace decision_core.
"""

import asyncio
import json
import socket
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

from interview_tools import CandidateTools, error_result


class ModelError(RuntimeError):
    pass


@dataclass(frozen=True)
class ToolChoice:
    name: str
    arguments: dict


class IntentModel(Protocol):
    async def choose(self, text: str, instruction: str, tools: list[dict]) -> ToolChoice:
        ...


class TextAssistant:
    def __init__(self, model: IntentModel, instruction: str):
        self.model = model
        self.instruction = instruction

    async def handle(self, text: str, tools: CandidateTools) -> dict:
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            return {'tool': 'interview_clarify', 'arguments': {},
                    'result': await tools.dispatch('interview_clarify', {})}
        try:
            choice = await self.model.choose(text, self.instruction, tools.schemas())
        except Exception:
            return {'tool': None, 'arguments': {}, 'result': error_result('MODEL_UNAVAILABLE')}
        if not isinstance(choice, ToolChoice):
            return {'tool': 'interview_clarify', 'arguments': {},
                    'result': await tools.dispatch('interview_clarify', {})}
        result = await tools.dispatch(choice.name, choice.arguments)
        return {'tool': choice.name, 'arguments': choice.arguments, 'result': result}


@dataclass(frozen=True)
class ModelConfig:
    base_url: str
    api_key: str = field(repr=False)
    model: str
    timeout_s: float = 30


class CompatibleChatModel:
    def __init__(self, config: ModelConfig):
        parsed = urllib.parse.urlsplit(config.base_url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment
                or not config.api_key or not config.model):
            raise ValueError('invalid model configuration')
        self.config = config
        self.last_error = None

    async def choose(self, text, instruction, tools):
        self.last_error = None
        try:
            return await asyncio.to_thread(self._choose, text, instruction, tools)
        except ModelError as error:
            # Codes are generated locally; never retain raw vendor responses or keys.
            self.last_error = str(error)
            raise

    def _choose(self, text, instruction, tools):
        payload = {
            'model': self.config.model,
            'messages': [{'role': 'system', 'content': instruction}, {'role': 'user', 'content': text}],
            'tools': tools, 'tool_choice': 'required', 'temperature': 0,
            'max_tokens': 512, 'stream': False,
        }
        request = urllib.request.Request(self.config.base_url.rstrip('/') + '/chat/completions',
                                         data=json.dumps(payload, ensure_ascii=False).encode(),
                                         headers={'Authorization': 'Bearer ' + self.config.api_key,
                                                  'Content-Type': 'application/json'}, method='POST')
        # Do not follow redirects with credentials. Configuration names the exact API.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        try:
            opener = urllib.request.build_opener(NoRedirect())
            with opener.open(request, timeout=self.config.timeout_s) as response:
                raw = response.read(262145)
            if len(raw) > 262144:
                raise ModelError('RESPONSE_TOO_LARGE')
            data = json.loads(raw)
            message = data['choices'][0]['message']
            calls = message.get('tool_calls', [])
            if len(calls) != 1:
                return ToolChoice('interview_clarify', {})
            function = calls[0]['function']
            arguments = json.loads(function['arguments'])
            if not isinstance(function['name'], str) or not isinstance(arguments, dict):
                raise ModelError('INVALID_RESPONSE')
            return ToolChoice(function['name'], arguments)
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            raise ModelError(f'HTTP_{status}') from None
        except ModelError:
            raise
        except TimeoutError:
            raise ModelError('MODEL_TIMEOUT') from None
        except urllib.error.URLError as error:
            if isinstance(error.reason, TimeoutError):
                raise ModelError('MODEL_TIMEOUT') from None
            if isinstance(error.reason, socket.gaierror):
                raise ModelError('MODEL_DNS_FAILED') from None
            if isinstance(error.reason, ssl.SSLError):
                raise ModelError('MODEL_TLS_FAILED') from None
            raise ModelError('MODEL_CONNECTION_FAILED') from None
        except json.JSONDecodeError:
            raise ModelError('INVALID_JSON_RESPONSE') from None
        except (KeyError, IndexError, TypeError):
            raise ModelError('INVALID_RESPONSE') from None
        except Exception:
            raise ModelError('MODEL_REQUEST_FAILED') from None
