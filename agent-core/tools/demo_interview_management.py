"""Real local HTTP management workflow using synthetic operators and a test DB.

Requires FastAPI/httpx. Tokens are generated in memory and never displayed.
Does not start Core/ROS, change deployed configuration, or send messages.
"""

from contextlib import closing
import hashlib
from pathlib import Path
import secrets
import sqlite3
import sys
import tempfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from fastapi import FastAPI
from fastapi.testclient import TestClient
from api.interview_management import router
from interview_management import ManagementService, OperatorRegistry
from interview_session import SessionStore


def main():
    print('本地 HTTP 管理演示：合成身份、临时令牌和数据库，无机器人或外部消息操作。')
    tokens = {name: secrets.token_urlsafe(32) for name in ('admin', 'examiner')}
    records = [{'principal_id': name, 'role': name, 'tenant_id': 'synthetic-tenant',
                'app_id': 'synthetic-app', 'examiner_ref': 'synthetic-examiner' if name == 'examiner' else '',
                'devices': ['synthetic-assistant-r1-b'],
                'token_sha256': hashlib.sha256(token.encode()).hexdigest()} for name, token in tokens.items()]
    clock = [1000.0]
    with tempfile.TemporaryDirectory(prefix='interview-management-demo-') as directory:
        path = Path(directory) / 'synthetic.db'
        app = FastAPI()
        app.state.interview_management = ManagementService(SessionStore(path, clock=lambda: clock[0]), OperatorRegistry(records))
        app.include_router(router)
        with TestClient(app) as client:
            def command(principal, action, body, key=None):
                response = client.post('/interview-management' + action, json=body,
                                       headers={'Authorization': 'Bearer ' + tokens[principal],
                                                'Idempotency-Key': key or uuid.uuid4().hex})
                assert response.status_code == 200, response.json()
                return response.json()

            created = command('admin', '/sessions', {'device_id': 'synthetic-assistant-r1-b'})
            session = created['session']['session_id']
            print('1. 管理员创建助理机器人B的待绑定场次。')
            unauthorized = client.post(f'/interview-management/sessions/{session}/start', json={},
                                        headers={'Idempotency-Key': uuid.uuid4().hex})
            assert unauthorized.status_code == 401
            print('2. 没有考官令牌的开始请求被拒绝：HTTP 401。')
            command('admin', f'/sessions/{session}/bind', {'examiner_id': 'examiner'})
            print('3. 管理员从可信名单确认本场考官。')
            command('examiner', f'/sessions/{session}/configure', {'duration_s': 60})
            started = command('examiner', f'/sessions/{session}/start', {}, 'synthetic-start-once')
            print('4. 本场考官设为60秒并开始。')
            clock[0] += 20
            replay = command('examiner', f'/sessions/{session}/start', {}, 'synthetic-start-once')
            assert replay['replayed'] and replay['session']['deadline_at'] == started['session']['deadline_at']
            print(f"5. 20秒后重试同一开始请求，剩余仍为{replay['session']['remaining_s']}秒。")
            ended = command('examiner', f'/sessions/{session}/end', {})
            assert ended['session']['state'] == 'ENDED'
            print('6. 本场考官提前结束，场次状态为ENDED。')
            with closing(sqlite3.connect(path)) as db:
                count = db.execute('SELECT count(*) FROM interview_management_requests').fetchone()[0]
            print(f'已保存{count}条管理操作凭据；重复开始没有增加一条。令牌未输出或存入操作凭据。')
    print('演示结束，临时数据库已清理。')


if __name__ == '__main__':
    main()
