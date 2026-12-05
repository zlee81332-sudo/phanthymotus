"""Real-model development harness; all sessions/identities/messages are synthetic.

Model calls require explicit configuration. This never installs a skill, touches
a live robot database, or sends a real examiner notification. Credentials are
read in memory and are not printed or included in evaluation reports.
"""

import argparse
import asyncio
import datetime
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from interview_notifications import InterviewContext, NotificationService
from interview_session import Examiner, SessionStore
from interview_text import CompatibleChatModel, ModelConfig, TextAssistant
from interview_tools import CandidateTools, CandidateTurn


SKILL_PATH = Path(__file__).resolve().parents[1] / 'skills/r1_interview_assistant.json'
CASES_PATH = Path(__file__).with_name('interview_intent_cases.json')


def load_config(landing_path=None):
    if landing_path:
        content = Path(landing_path).read_text()
        def value(label):
            match = re.search(r'^' + re.escape(label) + r'：\s*(.+)$', content, re.M)
            if not match:
                raise ValueError('模型配置不完整')
            return re.sub(r'\\([\\`*_{}\[\]()#+\-.!>])', r'\1', match[1].strip())
        return ModelConfig(value('LLM API URL'), value('LLM API KEY'), value('LLM 模型名称'))
    values = [os.environ.get(name, '') for name in
              ('INTERVIEW_LLM_BASE_URL', 'INTERVIEW_LLM_API_KEY', 'INTERVIEW_LLM_MODEL')]
    if not all(values):
        raise ValueError('请配置 INTERVIEW_LLM_BASE_URL、INTERVIEW_LLM_API_KEY、INTERVIEW_LLM_MODEL，或提供 --landing-config')
    return ModelConfig(*values)


async def run_one(model, instruction, text):
    with tempfile.TemporaryDirectory(prefix='r1-text-demo-') as directory:
        sessions = SessionStore(Path(directory) / 'synthetic.db', clock=lambda: 1000.0)
        session_id = sessions.create_pending('synthetic-r1', 'synthetic-tenant')['session_id']
        actor = Examiner('synthetic-tenant', 'synthetic-examiner', 'synthetic-app')
        # Fixture setup, not a candidate management capability.
        sessions.bind_verified(session_id, actor)
        sessions.configure(session_id, actor, 3600)
        sessions.start(session_id, actor)
        notifications = NotificationService(sessions)
        context = InterviewContext(session_id, 'synthetic-r1', 'synthetic-tenant')
        turn = CandidateTurn(context, uuid.uuid4().hex)
        return await TextAssistant(model, instruction).handle(text, CandidateTools(sessions, notifications, turn))


async def run(args):
    config = load_config(args.landing_config)
    model = CompatibleChatModel(config)
    skill = json.loads(SKILL_PATH.read_text())
    print('真实模型识别测试；场次和考官均为合成数据，不发送真实通知。', flush=True)
    if args.text:
        result = await run_one(model, skill['instruction'], args.text)
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
        if model.last_error:
            print('模型接口诊断代码：' + model.last_error, flush=True)
        return 0 if result['result'].get('ok') else 1
    cases = json.loads(CASES_PATH.read_text())
    rows = []
    for case in cases:
        started = time.monotonic()
        result = await run_one(model, skill['instruction'], case['text'])
        expected = case['expected']
        passed = (result['tool'] == expected['tool']
                  and all(result['arguments'].get(k) == v for k, v in expected.get('arguments', {}).items())
                  and (result['result'].get('ok') or result['result'].get('code') == 'NO_NOTIFICATION'))
        rows.append({'text': case['text'], 'expected': expected,
                     'actual': {'tool': result['tool'], 'arguments': result['arguments'],
                                'result': result['result']},
                     'passed': bool(passed), 'elapsed_s': round(time.monotonic() - started, 2)})
        print(f"{len(rows)}/{len(cases)} {'PASS' if passed else 'FAIL'} {case['text']} → {result['tool']}", flush=True)
        if result['result'].get('code') == 'MODEL_UNAVAILABLE':
            rows[-1]['model_error_code'] = model.last_error
            print('模型接口诊断代码：' + str(model.last_error), flush=True)
            print('模型请求失败，停止后续调用；不把未运行用例记作通过。', flush=True)
            break
    report = {'evaluated_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
              'model': config.model, 'case_count': len(cases), 'completed': len(rows),
              'passed': sum(row['passed'] for row in rows), 'cases': rows,
              'scope': 'synthetic text routing only; no ASR, robot, Feishu or deployed Motus verification'}
    if args.report:
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(f"结果：{report['passed']}/{report['completed']}，预定 {report['case_count']} 项。", flush=True)
    return 0 if report['passed'] == report['case_count'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--landing-config', help='明确指定包含机器人模型配置的本地 landing 文档；不复制其中凭据')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--text', help='一条合成测试语句；不会建立历史对话')
    mode.add_argument('--evaluate', action='store_true', help='运行固定合成用例，每项调用一次模型')
    parser.add_argument('--report', help='评估结果 JSON 路径；不包含凭据或模型原始响应')
    args = parser.parse_args()
    try:
        return asyncio.run(run(args))
    except (ValueError, OSError):
        print('配置或文件不可用；请检查配置来源和文件权限。', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
