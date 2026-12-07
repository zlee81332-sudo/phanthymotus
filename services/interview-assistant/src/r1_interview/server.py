"""Motus-compatible HTTP MCP entry point. No operator or capability issuer routes."""
import argparse
import copy
import json
import os
from pathlib import Path

from aiohttp import web

from .gateway import CandidateGateway
from .interview_lifecycle import LifecycleWorker
from .interview_session import SessionStore
from .turns import Scope


TOOL = {
    'name': 'interview_session',
    'description': '固定助理机器人的本场时间与考官联络。需可信输入凭据；不能管理场次或更改收件人。',
    'type': 'processor', 'multiInstance': False,
    'inputSchema': {
        'type': 'object', 'additionalProperties': False, 'required': ['action'],
        'properties': {
            'action': {'type': 'string', 'enum': ['info', 'status', 'notify', 'notification_status']},
            'turn_token': {'type': 'string', 'minLength': 1, 'maxLength': 2048},
            'kind': {'type': 'string', 'enum': ['HELP', 'REVIEW']},
            '_trace_id': {'type': 'string', 'maxLength': 256},
            'instance_id': {'type': 'string', 'maxLength': 256},
        },
        'allOf': [
            {'if': {'properties': {'action': {'enum': ['status', 'notify', 'notification_status']}}},
             'then': {'required': ['turn_token']}},
            {'if': {'properties': {'action': {'const': 'notify'}}}, 'then': {'required': ['kind']}},
        ],
    },
}


class RPC:
    def __init__(self, gateway):
        self.gateway = gateway

    @staticmethod
    def error(rid, code, message):
        return {'jsonrpc': '2.0', 'id': rid, 'error': {'code': code, 'message': message}}

    async def handle(self, body):
        if (not isinstance(body, dict) or body.get('jsonrpc') != '2.0'
                or not isinstance(body.get('method'), str) or not isinstance(body.get('params', {}), dict)
                or set(body) - {'jsonrpc', 'id', 'method', 'params'}):
            return self.error(None, -32600, 'Invalid request')
        rid = body.get('id')
        method = body['method']
        params = body.get('params', {})
        if method == 'notifications/initialized' and 'id' not in body:
            return None
        if type(rid) not in (str, int) or (isinstance(rid, str) and len(rid) > 128):
            return self.error(None, -32600, 'Request id required')
        if method == 'initialize':
            result = {'protocolVersion': '2024-11-05', 'capabilities': {'tools': {}},
                      'serverInfo': {'name': 'r1-interview-assistant', 'version': '0.2.0'}}
        elif method == 'tools/list':
            result = {'tools': [copy.deepcopy(TOOL)]}
        elif method == 'resources/list':
            result = {'resources': []}
        elif method == 'tools/call':
            if set(params) != {'name', 'arguments'} or params['name'] != TOOL['name']:
                return self.error(rid, -32602, 'Unknown tool or invalid parameters')
            value = await self.gateway.call(params['arguments'])
            result = {'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=False)}],
                      'isError': value.get('ok') is False}
        else:
            return self.error(rid, -32601, 'Method not found')
        return {'jsonrpc': '2.0', 'id': rid, 'result': result}


def create_app(gateway, *, input_runtime=None):
    app = web.Application(client_max_size=8192)
    rpc = RPC(gateway)
    gateway.input_runtime = input_runtime

    async def endpoint(request):
        try:
            body = await request.json()
        except web.HTTPRequestEntityTooLarge:
            return web.json_response(RPC.error(None, -32600, 'Request too large'), status=413)
        except (ValueError, UnicodeError):
            return web.json_response(RPC.error(None, -32700, 'Parse error'), status=400)
        try:
            result = await rpc.handle(body)
        except Exception:
            # Never return raw exception, argument, token, DB path or recipient.
            result = RPC.error(body.get('id') if isinstance(body, dict) else None, -32603, 'Internal service error')
        return web.Response(status=202) if result is None else web.json_response(result)

    async def lifecycle(_):
        worker = LifecycleWorker(gateway.sessions)
        await worker.start()
        try:
            if input_runtime is not None:
                await input_runtime.start()
            yield
        finally:
            try:
                if input_runtime is not None:
                    await input_runtime.stop()
            finally:
                await worker.stop()

    app.router.add_post('/mcp', endpoint)
    app.cleanup_ctx.append(lifecycle)
    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--state-dir', required=True, type=Path)
    parser.add_argument('--device-id', required=True)
    parser.add_argument('--tenant-id', required=True)
    parser.add_argument('--app-id', required=True)
    parser.add_argument('--source-id', required=True)
    parser.add_argument('--port', type=int, default=18682)
    parser.add_argument('--input-config', type=Path)
    args = parser.parse_args()
    scope = Scope(args.device_id, args.tenant_id, args.app_id, args.source_id)
    args.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    if args.state_dir.is_symlink() or args.state_dir.stat().st_mode & 0o077:
        parser.error('state directory must be private (0700), not a symlink')
    path = args.state_dir / 'interview.db'
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    except FileExistsError:
        pass
    if path.is_symlink() or path.stat().st_mode & 0o077:
        parser.error('database must be private (0600), not a symlink')
    gateway = CandidateGateway(SessionStore(path), scope)
    from .input_runtime import from_file
    runtime = from_file(args.input_config, gateway) if args.input_config is not None else None
    # Input is opt-in; notification transport and operator HTTP remain absent.
    web.run_app(create_app(gateway, input_runtime=runtime), host='127.0.0.1', port=args.port, access_log=None)


if __name__ == '__main__':
    main()
