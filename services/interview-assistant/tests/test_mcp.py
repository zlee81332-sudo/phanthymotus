"""Actual platform discovery, JSON-RPC client and schemas against ephemeral HTTP."""
import ast
import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock

import aiohttp
from aiohttp.test_utils import TestClient, TestServer

BASE = Path(__file__).resolve().parents[1]
ROOT = BASE.parents[1]
sys.path.insert(0, str(BASE / 'src'))
from r1_interview.gateway import CandidateGateway
from r1_interview.interview_session import SessionStore
from r1_interview.server import TOOL, create_app
from r1_interview.turns import Scope


def platform_function(file, name, scope):
    tree = ast.parse((ROOT / file).read_text())
    node = next(n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    exec(compile(ast.Module(body=[node], type_ignores=[]), file, 'exec'), scope)
    return scope[name]


class MCP(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.gateway = CandidateGateway(SessionStore(Path(temp.name) / 'state.db'), Scope('assistant-b', 'tenant', 'cli_app', '/asr'))
        self.client = TestClient(TestServer(create_app(self.gateway)))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def rpc(self, method, params=None, **fields):
        body = dict(jsonrpc='2.0', id=1, method=method, params=params or {})
        body.update(fields)
        response = await self.client.post('/mcp', json=body)
        return await response.json()

    async def test_actual_platform_ping_discovers_card_and_reads_info(self):
        ping = platform_function('agent-core/src/api/mcp_manage.py', '_ping_mcp_http',
                                 {'asyncio': asyncio, 'aiohttp': aiohttp, 'json': json})
        result = await ping(str(self.client.make_url('/mcp')))
        self.assertEqual(result['server_name'], 'r1-interview-assistant')
        self.assertEqual(result['device_type'], 'interview_assistant')
        self.assertEqual([t['name'] for t in result['tools']], ['interview_session'])
        self.assertEqual(result['resources'], [])

    async def test_actual_platform_client_and_schema_converter(self):
        scope = {'aiohttp': aiohttp, 'JRPC_ERROR_KEY': '_jrpc_error'}
        jrpc = platform_function('agent-core/src/mcp_client.py', '_jrpc', scope)
        schema = platform_function('agent-core/src/mcp_client.py', '_to_openai_schema', {})
        exported = schema('fixture', TOOL)
        self.assertEqual(exported[0]['name'], 'mcp__fixture__interview_session')
        self.assertNotIn('examiner_ref', exported[0]['parameters']['properties'])
        async with aiohttp.ClientSession() as session:
            result = await jrpc(session, str(self.client.make_url('/mcp')), 'tools/call',
                                {'name': 'interview_session', 'arguments': {'action': 'info', 'instance_id': 'fixture'}})
            value = json.loads(result['content'][0]['text'])
            self.assertFalse(value['notification_transport_connected'])
            failure = await jrpc(session, str(self.client.make_url('/mcp')), 'tools/call',
                                 {'name': 'issue_turn', 'arguments': {}})
            self.assertIn('_jrpc_error', failure)

    async def test_no_issuer_operator_or_arbitrary_management_routes(self):
        tools = (await self.rpc('tools/list'))['result']['tools']
        self.assertEqual(tools[0]['inputSchema']['properties']['action']['enum'], ['info', 'status', 'notify', 'notification_status'])
        for path in ['/operator', '/issue-turn', '/interview-management', '/management']:
            response = await self.client.post(path, json={})
            self.assertEqual(response.status, 404)
        result = await self.rpc('tools/call', {'name': 'interview_session', 'arguments': {'action': 'notify', 'turn_token': 'fake', 'kind': 'HELP'}})
        self.assertTrue(result['result']['isError'])

    async def test_errors_and_notifications_do_not_execute_writes(self):
        for body in [[], {'jsonrpc': '1.0', 'id': 1, 'method': 'tools/list'},
                     {'jsonrpc': '2.0', 'method': 'tools/call', 'params': {'name': 'interview_session', 'arguments': {'action': 'notify'}}}]:
            response = await self.client.post('/mcp', json=body)
            self.assertIn('error', await response.json())
        response = await self.client.post('/mcp', data='bad json')
        self.assertEqual(response.status, 400)
        response = await self.client.post('/mcp', json={'jsonrpc': '2.0', 'method': 'notifications/initialized'})
        self.assertEqual(response.status, 202)
        self.assertEqual((await self.rpc('not-supported'))['error']['code'], -32601)

    async def test_configured_input_is_discovered_and_stopped_with_app(self):
        class Runtime:
            start = AsyncMock()
            stop = AsyncMock()
            def info(self):
                return {'asr_bridge_active': True, 'trusted_ingress_connected': False}
        runtime = Runtime()
        other = TestClient(TestServer(create_app(self.gateway, input_runtime=runtime)))
        await other.start_server()
        try:
            ping = platform_function('agent-core/src/api/mcp_manage.py', '_ping_mcp_http',
                                     {'asyncio': asyncio, 'aiohttp': aiohttp, 'json': json})
            result = await ping(str(other.make_url('/mcp')))
            self.assertEqual(result['topic_in'], [{'topic': '/asr', 'format': 'data/json'}])
            runtime.start.assert_awaited_once()
        finally:
            await other.close()
        runtime.stop.assert_awaited_once()

    async def test_oversized_body_is_bounded(self):
        response = await self.client.post('/mcp', data='x'*10000)
        self.assertEqual(response.status, 413)
