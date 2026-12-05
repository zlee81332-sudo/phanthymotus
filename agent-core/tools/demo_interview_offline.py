"""Run a synthetic binding/timer walkthrough with no robot, network or live DB.

The in-memory envelope lookup is a test double, NOT transport authentication.
This program is intentionally separate from the production runtime.
"""

import pathlib
import secrets
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'src'))
from interview_binding import BindingEvent, BindingService
from interview_session import Examiner, SessionError, SessionStore


def main():
    print('离线演示：合成身份、假时钟、临时数据库，无网络和硬件操作。')
    clock = [1000.0]
    with tempfile.TemporaryDirectory(prefix='r1-interview-demo-') as directory:
        path = pathlib.Path(directory) / 'demo.db'
        sessions = SessionStore(path, clock=lambda: clock[0])
        envelopes = {}

        def synthetic_verifier(envelope):
            # Only exact envelopes created by this demo are accepted.
            return envelopes[envelope]

        bindings = BindingService(sessions, tenant_id='synthetic-tenant', app_id='synthetic-app',
                                  examiners=frozenset({'synthetic-examiner'}),
                                  verifier=synthetic_verifier)
        session_id = sessions.create_pending('synthetic-r1', 'synthetic-tenant')['session_id']
        challenge = bindings.issue(session_id, 'synthetic-r1')
        print('1. 已创建待绑定场次及一次性凭据，凭据内容不输出。')
        try:
            bindings.redeem(b'forged-envelope')
        except SessionError as error:
            print(f'2. 未通过验证的事件被拒绝：{error}。')

        envelope = secrets.token_bytes(32)
        envelopes[envelope] = BindingEvent(
            tenant_id='synthetic-tenant', app_id='synthetic-app', event_id='synthetic-event-1',
            examiner_ref='synthetic-examiner', occurred_at=clock[0], session_id=session_id,
            device_id='synthetic-r1', challenge_id=challenge['challenge_id'], token=challenge['token'])
        bindings.redeem(envelope)
        actor = Examiner('synthetic-tenant', 'synthetic-examiner', 'synthetic-app')
        sessions.configure(session_id, actor, 60)
        sessions.start(session_id, actor)
        print('3. 合成考官绑定成功，确认 60 秒并开始。')
        clock[0] += 20
        print(f"4. 假时钟前进 20 秒，剩余 {sessions.status(session_id)['remaining_s']} 秒。")
        restarted = SessionStore(path, clock=lambda: clock[0])
        print(f"5. 重新创建服务对象模拟重启，剩余 {restarted.status(session_id)['remaining_s']} 秒。")
        try:
            bindings.redeem(envelope)
        except SessionError as error:
            print(f'6. 重复事件被拒绝：{error}。')
        clock[0] += 40
        restarted.recover()
        state = restarted.status(session_id)
        print(f"7. 到达截止时间，状态 {state['state']}，剩余 {state['remaining_s']} 秒。")
    print('演示结束，临时数据已清理；飞书投递和设备播报仍待接入。')


if __name__ == '__main__':
    main()
