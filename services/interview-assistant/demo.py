"""Offline flow with synthetic trusted input, fake clock and simulated delivery."""
import asyncio
import json
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent / 'src'))
from r1_interview.gateway import CandidateGateway
from r1_interview.interview_notifications import Accepted
from r1_interview.interview_session import Examiner, SessionStore
from r1_interview.server import RPC
from r1_interview.turns import Scope, VerifiedInput


async def main():
    print('离线演示：机器人A供实操，B为助理；合成身份、假时钟、临时数据库，没有网络或真实通知。')
    with tempfile.TemporaryDirectory() as directory:
        now = [1000.0]
        path = Path(directory) / 'state.db'
        sessions = SessionStore(path, clock=lambda: now[0])
        actor = Examiner('demo-tenant', 'ou_synthetic_examiner', 'cli_demo')
        # Trusted local fixture only: not a proposed production authorization route.
        sid = sessions.create_pending('assistant-b', actor.tenant_id, actor.app_id)['session_id']
        sessions.bind_verified(sid, actor)
        sessions.configure(sid, actor, 60)
        sessions.start(sid, actor)
        gateway = CandidateGateway(sessions, Scope('assistant-b', actor.tenant_id, actor.app_id, '/demo/asr'), offline_queue=True)
        rpc = RPC(gateway)
        event_counter = 0
        async def call(action, **args):
            nonlocal event_counter
            event_counter += 1
            # Simulation seam: authenticating/capturing a real ASR event remains future work.
            token = gateway.authority.issue(VerifiedInput('/demo/asr', f'input-{event_counter}', now[0]))
            result = await rpc.handle({'jsonrpc': '2.0', 'id': event_counter, 'method': 'tools/call',
                                      'params': {'name': 'interview_session', 'arguments': {'action': action, 'turn_token': token, **args}}})
            return json.loads(result['result']['content'][0]['text'])
        now[0] += 20
        status = await call('status')
        assert status['remaining_s'] == 40
        print('查时：' + status['message'])
        help_result = await call('notify', kind='HELP')
        print('求助：' + help_result['message'])
        deliveries = []
        class SimulatedSender:
            async def send(self, delivery):
                assert delivery.examiner_ref == 'ou_synthetic_examiner'
                deliveries.append(delivery)
                return Accepted('om_offline_fixture')
        await gateway.notifications.dispatch(gateway.notifications.claim(), SimulatedSender())
        result = await call('notification_status')
        assert result['state'] == 'SENT'
        print('模拟回执：仅模拟平台受理；没有真实发送或已读证据。')
        review = await call('notify', kind='REVIEW')
        assert review['state'] == 'QUEUED'
        assert sessions.status(sid)['state'] == 'RUNNING'
        restarted = SessionStore(path, clock=lambda: now[0])
        assert restarted.status(sid)['remaining_s'] == 40
        print('验收请求不结束计时；重新打开存储后仍剩40秒。')
        now[0] += 40
        restarted.sweep_due()
        assert restarted.status(sid)['state'] == 'EXPIRED'
        assert gateway.notifications.claim() is None
        assert len(deliveries) == 1
        print('到期：状态EXPIRED，待发验收通知取消；累计仅1次模拟发送。')
        print('PASS: independent MCP flow, fixed recipient, persisted deadline, REVIEW keeps timer, expiry cancels queued notification.')


if __name__ == '__main__':
    asyncio.run(main())
