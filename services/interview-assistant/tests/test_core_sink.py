"""Fixed loopback Core transport and actual Core event handler, isolated HTTP."""
import ast
from pathlib import Path
import json
import sys
import unittest
from unittest.mock import AsyncMock

import fastapi
from pydantic import BaseModel
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE / 'src'))
from r1_interview.core_sink import CoreEventSink
from r1_interview.input_bridge import CoreRejected


class CoreSinkTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.token = 'synthetic-core-token-xxxxxxxx'
        self.calls = []
        self.result = {'code': 200}
        self.status = 200
        self.redirect_calls = 0
        self.event_bus = type('Bus', (), {'enqueue': AsyncMock()})()
        self.push = AsyncMock()
        path = BASE.parents[1] / 'agent-core/src/api/event.py'
        tree = ast.parse(path.read_text())
        scope = dict(BaseModel=BaseModel, event_bus=self.event_bus, push_event=self.push,
                     router=fastapi.APIRouter(prefix='/event'))
        nodes = [n for n in tree.body if isinstance(n,(ast.ClassDef,ast.AsyncFunctionDef))]
        exec(compile(ast.Module(body=nodes,type_ignores=[]),str(path),'exec'),scope)
        self.core = scope
        async def handler(request):
            self.calls.append(request.headers.get('Authorization'))
            if request.headers.get('Authorization') != 'Bearer ' + self.token:
                return web.json_response({'error': 'no'}, status=401)
            if self.status == 302:
                return web.Response(status=302, headers={'Location': '/redirect'})
            if self.status == 200 and self.result == {'code':200}:
                value = await self.core['receive_event'](self.core['EventRequest'](**await request.json()))
            else:
                value = self.result
            return web.json_response(value, status=self.status)
        async def redirected(request):
            self.redirect_calls += 1
            return web.json_response({'code':200})
        app = web.Application()
        app.router.add_post('/api/event', handler)
        app.router.add_post('/redirect', redirected)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        self.sink = CoreEventSink(str(self.client.make_url('/api/event')), self.token, test_http=True)
        self.packet = {'source':'interview:asr:assistant-b',
                       'text':json.dumps({'recognized_text':'synthetic voice','turn_token':'synthetic-capability'}),
                       'payload':{'input_type':'interview_asr','turn_token':'synthetic-capability'}}

    async def test_real_core_handler_accepts_packet_and_enqueues_same_capability(self):
        await self.sink.send(self.packet)
        self.assertEqual(self.calls, ['Bearer ' + self.token])
        call = self.event_bus.enqueue.await_args.kwargs
        self.assertEqual(call['source'], self.packet['source'])
        self.assertEqual(call['payload']['turn_token'], 'synthetic-capability')
        self.assertEqual(json.loads(call['text'])['recognized_text'], 'synthetic voice')
        self.push.assert_awaited_once()

    async def test_no_redirect_or_credential_forwarding(self):
        self.status = 302
        with self.assertRaises(RuntimeError):
            await self.sink.send(self.packet)
        self.assertEqual(self.redirect_calls, 0)

    async def test_explicit_rejection_and_server_errors_are_different(self):
        self.status = 401
        with self.assertRaises(CoreRejected):
            await self.sink.send(self.packet)
        self.status = 500
        with self.assertRaises(RuntimeError):
            await self.sink.send(self.packet)
        self.event_bus.enqueue.assert_not_awaited()

    async def test_missing_wrong_or_boolean_acceptance_is_unknown(self):
        for body in [{}, {'code':0}, {'code':True}, [], {'code':200,'data':'x'*9000}]:
            self.result = body
            with self.assertRaises(RuntimeError):
                await self.sink.send(self.packet)

    async def test_fixed_url_rejects_external_hosts_plain_http_and_embedded_auth(self):
        for url in ['http://127.0.0.1/api/event','https://example.invalid/api/event',
                    'https://secret@localhost/api/event','https://localhost/api/event?token=secret',
                    'https://localhost/not-event','https://localhost/api/event#fragment']:
            with self.assertRaises(ValueError):
                CoreEventSink(url,self.token)
        with self.assertRaises(ValueError):
            CoreEventSink('https://localhost/api/event','short')
        self.assertTrue(self.sink._ssl.check_hostname)
        self.assertEqual(self.sink._ssl.verify_mode.name, 'CERT_REQUIRED')
