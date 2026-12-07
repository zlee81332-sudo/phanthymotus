"""Local, disposable management UI demo. No ROS, production config or real sends.

Requires the isolated management test environment plus uvicorn.
Credentials are intentionally public synthetic fixtures; bind loopback only.
"""
import argparse
import hashlib
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
import uvicorn
from api.interview_management import router
from interview_management import ManagementService, OperatorRegistry
from interview_session import SessionStore
from interview_examiner_roster import ExaminerRoster

DEMO_TOKENS = {role: 'demo-only-' + role + '-not-a-real-credential-' + 'x' * 32
               for role in ('admin', 'examiner')}


def make_app(db_path):
    principals = [dict(principal_id=role, role=role, tenant_id='demo-tenant', app_id='cli_demo',
                       examiner_ref='ou_demo_examiner' if role == 'examiner' else '',
                       devices=['assistant-r1-b'], token_sha256=hashlib.sha256(token.encode()).hexdigest())
                  for role, token in DEMO_TOKENS.items()]
    api = FastAPI()
    api.state.interview_management = ManagementService(
        SessionStore(db_path), OperatorRegistry(principals), examiner_self_service=True)
    roster = ExaminerRoster(db_path)
    roster.redeem(roster.issue_code('cli_demo'), 'cli_demo', 'ou_demo_examiner', 'demo-tenant', False)
    api.include_router(router)
    app = FastAPI()
    app.mount('/api', api)
    app.mount('/', StaticFiles(directory=ROOT / 'web', html=True))
    return app


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=18679)
    args = parser.parse_args()
    print(f'Local disposable demo: http://127.0.0.1:{args.port}/interview-management.html')
    print('Use DEMO_TOKENS in this script; these synthetic credentials must never be deployed.')
    with tempfile.TemporaryDirectory(prefix='interview-ui-demo-') as directory:
        uvicorn.run(make_app(Path(directory) / 'demo.db'), host='127.0.0.1', port=args.port, log_level='warning')
