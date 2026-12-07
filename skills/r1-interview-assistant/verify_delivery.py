"""Check delivery against unchanged platform schema/import/activation code.

No installed skills, Core process, database, browser or robot is modified.
This verifies a draft's format and isolation, not runtime capability or acceptance.
"""
import ast
import asyncio
import datetime
import json
from pathlib import Path
import re
import subprocess
import types
import typing

ROOT = Path(__file__).resolve().parents[2]


def load_functions(path, names, scope, *, method=None):
    tree = ast.parse(path.read_text())
    nodes = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
    if method:
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == method[0])
        nodes.append(next(n for n in cls.body if isinstance(n, ast.AsyncFunctionDef) and n.name == method[1]))
    if len(nodes) != len(names) + bool(method):
        raise RuntimeError('platform source shape changed; review verifier')
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(path), 'exec'), scope)


def main():
    import fastapi
    from fastapi.testclient import TestClient

    # Also checks staged/worktree differences, not just committed HEAD.
    diff = subprocess.check_output(['git', 'diff', 'origin/main', '--', 'agent-core'], cwd=ROOT, text=True)
    if diff:
        raise RuntimeError('delivery modifies Core; review before proceeding')
    definition = json.loads((Path(__file__).parent / 'skill.json').read_text())
    private_tools = {'interview_status', 'notify_examiner', 'notification_status',
                     'interview_guidance', 'interview_clarify'}
    if private_tools & set(definition['requiredTools']):
        raise RuntimeError('prototype-only tools cannot be draft dependencies')

    config = types.SimpleNamespace(main={'skills': {'installed': []}})
    scope = dict(fastapi=fastapi, json=json, re=re, config=config, datetime=datetime,
                 typing=typing, router=fastapi.APIRouter(prefix='/skills'),
                 _runtime_activated=set(), _ABSENT=object())
    load_functions(ROOT / 'agent-core/src/event/skills.py',
                   {'installed_skills', 'visible_skills', 'get_active_skills'}, scope,
                   method=('Tools', 'activate_skill'))
    scope['_skills_mod'] = types.SimpleNamespace(installed_skills=scope['installed_skills'])
    load_functions(ROOT / 'agent-core/src/api/skills.py',
                   {'validate_local_skill', '_same_field', 'import_local_skill', 'list_skills'}, scope)
    # Uses the platform's real handlers and validation functions. Only config storage
    # and unrelated Core imports are replaced; there is no copied validator.
    normalized = scope['validate_local_skill'](definition)
    app = fastapi.FastAPI()
    app.include_router(scope['router'])
    with TestClient(app) as client:
        response = client.post('/skills/import', json=definition)
        assert response.status_code == 200, response.text
        assert response.json()['data']['already'] is False
        response = client.post('/skills/import', json=definition)
        assert response.status_code == 200 and response.json()['data']['already'] is True
        installed = client.get('/skills').json()['data']
        assert len(installed) == 1 and installed[0]['requiredTools'] == definition['requiredTools']
        assert scope['get_active_skills']() == []
        result = asyncio.run(scope['activate_skill'](None, definition['slug']))
        assert '已激活' in result
        assert scope['get_active_skills']()[0]['instruction'] == normalized['instruction']
        changed = {**definition, 'instruction': 'conflicting replacement'}
        assert client.post('/skills/import', json=changed).status_code == 409
        assert config.main['skills']['installed'][0]['instruction'] == normalized['instruction']
        assert len(config.main['skills']['installed']) == 1
    print('PASS: Core equals origin/main; existing Skill schema, HTTP import/list/retry/conflict, activation verified in memory.')
    print('NOT VERIFIED: connected cards, trusted session/identity/notification capabilities, robot execution, marketplace publication and acceptance.')


if __name__ == '__main__':
    main()
