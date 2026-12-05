"""Simulate the real DDS callback boundary; no ROS, network or live database.

The fake model always chooses HELP. This demonstrates routing isolation, not
language recognition. Replies go to stdout; examiner notifications remain queued.
"""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import topic_subscriber
from interview_notifications import NotificationService
from interview_runtime import CandidateRuntime, SourceRoute
from interview_session import Examiner, SessionStore
from interview_text import TextAssistant, ToolChoice


class FakeModel:
    async def choose(self, text, instruction, tools):
        return ToolChoice('notify_examiner', {'kind': 'HELP'})


async def main():
    print('模拟 DDS 回调与假模型，只验证场次路由，不使用真实模型、机器人或飞书。')
    with tempfile.TemporaryDirectory(prefix='interview-ingress-demo-') as directory:
        path = Path(directory) / 'synthetic.db'
        sessions = SessionStore(path, clock=lambda: 1000.0)
        actor = Examiner('synthetic-tenant', 'synthetic-examiner', 'synthetic-app')

        def route(topic, device):
            session_id = sessions.create_pending(device, actor.tenant_id)['session_id']
            sessions.bind_verified(session_id, actor)
            sessions.configure(session_id, actor, 3600)
            sessions.start(session_id, actor)
            return SourceRoute(topic, session_id, device, actor.tenant_id)

        async def reply(event):
            payload = event['payload']
            print(f"【{payload.get('device_id', '入口')}】{payload.get('state', payload.get('code'))}：{payload['message']}")

        runtime = CandidateRuntime(sessions, NotificationService(sessions),
                                   TextAssistant(FakeModel(), 'synthetic instruction'), reply)
        a, b = route('/synthetic/a/asr', '设备A'), route('/synthetic/b/asr', '设备B')
        runtime.install_route(a)
        runtime.install_route(b)
        old_ingress = topic_subscriber._candidate_ingress
        topic_subscriber._candidate_ingress = runtime.offer
        try:
            print('1. 两台设备分别求助；设备A的载荷故意填写设备B的场次。')
            await topic_subscriber._deliver_topic(a.topic, json.dumps({'text': 'synthetic-help-a', 'session_id': b.session_id}))
            await topic_subscriber._deliver_topic(b.topic, 'synthetic-help-b')
            await runtime.process_next()
            await runtime.process_next()
            print('2. 设备A有旧输入排队，此时结束旧场并切换新场。')
            await topic_subscriber._deliver_topic(a.topic, 'queued-before-session-change')
            sessions.end(a.session_id, actor)
            new_a = route(a.topic, a.device_id)
            runtime.install_route(new_a)
            await runtime.process_next()
            print('3. 撤销设备B入口，后续输入不得回退到通用 Agent。')
            runtime.remove_route(b.topic)
            await topic_subscriber._deliver_topic(b.topic, 'input-after-revocation')
            with closing(sqlite3.connect(path)) as db:
                counts = [db.execute('SELECT count(*) FROM interview_notifications WHERE session_id=?',
                                     (item.session_id,)).fetchone()[0] for item in (a, b, new_a)]
            assert counts == [1, 1, 0]
            print('验证通过：设备A旧场和设备B各记录过一次请求，设备A新场没有收到旧输入的求助。')
            print('没有执行真实发送或设备播报，临时数据将在退出后清理。')
        finally:
            topic_subscriber._candidate_ingress = old_ingress
            await runtime.stop()


if __name__ == '__main__':
    asyncio.run(main())
