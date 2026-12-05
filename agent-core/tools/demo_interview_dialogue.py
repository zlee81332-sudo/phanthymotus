"""Bounded multi-turn demo. Default fake model; --live uses the configured API.

All input, identities and sessions are synthetic. No notifications leave the
temporary database, and candidate utterances are not stored in dialogue memory.
"""

import argparse
import asyncio
from contextlib import closing
import datetime
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from interview_dialogue import DialogueAssistant
from interview_notifications import InterviewContext, NotificationService
from interview_session import Examiner, SessionStore
from interview_text import CompatibleChatModel, ToolChoice
from interview_tools import CandidateTools, CandidateTurn
from interview_text_demo import load_config, save_report, SKILL_PATH

CASES_PATH = Path(__file__).with_name('interview_dialogue_cases.json')


class DemoModel:
    async def choose(self, text, instruction, tools):
        if text == '第二种' and '可信运行时的本场澄清上下文' in instruction:
            return ToolChoice('notify_examiner', {'kind': 'HELP'})
        if text == '第三种' and '可信运行时的本场澄清上下文' in instruction:
            return ToolChoice('notify_examiner', {'kind': 'REVIEW'})
        if text.startswith('先别'):
            return ToolChoice('interview_clarify', {'mode': 'DISMISS'})
        return ToolChoice('interview_clarify', {'mode': 'ASK'})


async def run(args):
    skill = json.loads(SKILL_PATH.read_text())
    scenarios = json.loads(CASES_PATH.read_text())
    model = CompatibleChatModel(load_config(args.landing_config)) if args.live else DemoModel()
    report = {'evaluated_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
              'mode': 'live_model' if args.live else 'fake_model',
              'model': model.config.model if args.live else 'scripted_demo',
              'instruction_sha256': hashlib.sha256(skill['instruction'].encode()).hexdigest(),
              'case_file_sha256': hashlib.sha256(CASES_PATH.read_bytes()).hexdigest(),
              'planned_scenarios': len(scenarios), 'planned_steps': sum(len(c['steps']) for c in scenarios),
              'completed_steps': 0, 'passed_steps': 0, 'passed_scenarios': 0,
              'status': 'RUNNING', 'scenarios': [],
              'scope': 'synthetic conversation with fake clocks; no ASR, robot or real examiner delivery'}
    print('真实模型多轮验证' if args.live else '假模型多轮流程演示（不代表自然语言识别结果）', flush=True)
    save_report(args.report, report)
    stop = False
    for index, case in enumerate(scenarios, 1):
        clock = [1000.0]
        with tempfile.TemporaryDirectory(prefix='interview-dialogue-demo-') as directory:
            path = Path(directory) / 'synthetic.db'
            sessions = SessionStore(path, clock=lambda: clock[0])
            session = sessions.create_pending('synthetic-assistant-r1', 'synthetic-tenant')['session_id']
            actor = Examiner('synthetic-tenant', 'synthetic-examiner', 'synthetic-app')
            sessions.bind_verified(session, actor)
            sessions.configure(session, actor, 3600)
            sessions.start(session, actor)
            notifications = NotificationService(sessions)
            context = InterviewContext(session, 'synthetic-assistant-r1', 'synthetic-tenant')
            dialogue = DialogueAssistant(model, skill['instruction'], clock=lambda: clock[0])
            row = {'name': case['name'], 'steps': [], 'expected_notifications': case['expected_notifications']}
            report['scenarios'].append(row)
            print(f"场景 {index}：{case['name']}", flush=True)
            for step_index, step in enumerate(case['steps'], 1):
                clock[0] += step.get('advance_s', 0)
                tools = CandidateTools(sessions, notifications, CandidateTurn(context, f'case-{index}-step-{step_index}'))
                answer = await dialogue.handle(step['text'], tools)
                expected, result = step['expected'], answer['result']
                passed = (answer['tool'] == expected['tool'] and result.get('ok') is True
                          and all(result.get(key) == value for key, value in expected.items() if key != 'tool'))
                row['steps'].append({'text': step['text'], 'advance_s': step.get('advance_s', 0),
                                     'expected': expected, 'actual': answer, 'passed': passed})
                report['completed_steps'] += 1
                report['passed_steps'] += int(passed)
                print(f"  考生：{step['text']}\n  助理：{result['message']} [{'PASS' if passed else 'FAIL'}]", flush=True)
                if result.get('code') == 'MODEL_UNAVAILABLE':
                    row['steps'][-1]['model_error_code'] = getattr(model, 'last_error', None)
                    report['status'] = 'STOPPED_ON_MODEL_ERROR'
                    stop = True
                save_report(args.report, report)
                if stop:
                    break
            with closing(sqlite3.connect(path)) as db:
                row['actual_notifications'] = db.execute('SELECT count(*) FROM interview_notifications').fetchone()[0]
            row['passed'] = (len(row['steps']) == len(case['steps']) and all(s['passed'] for s in row['steps'])
                             and row['actual_notifications'] == row['expected_notifications'])
            report['passed_scenarios'] += int(row['passed'])
            dialogue.clear()
            save_report(args.report, report)
        if stop:
            break
    if report['status'] == 'RUNNING':
        report['status'] = 'COMPLETE'
    save_report(args.report, report)
    print(f"结果：{report['passed_scenarios']}/{report['planned_scenarios']} 场景，"
          f"{report['passed_steps']}/{report['completed_steps']} 已执行步骤；通知均未真实发送。", flush=True)
    return 0 if report['passed_scenarios'] == report['planned_scenarios'] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='显式启用真实模型，默认使用假模型')
    parser.add_argument('--landing-config', help='模型配置文档路径，仅在 --live 下读取')
    parser.add_argument('--report', help='逐步骤保存的合成测试报告路径')
    args = parser.parse_args()
    try:
        return asyncio.run(run(args))
    except (ValueError, OSError):
        print('配置或文件不可用，请检查配置来源。', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
