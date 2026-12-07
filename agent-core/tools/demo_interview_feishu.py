"""Offline Feishu notice walkthrough with synthetic HTTP, no live credentials.

Run in the test virtualenv with aiohttp. Patches every HTTP session used here;
never starts a real Channel, opens a websocket, or reads Core/landing config.
"""
import asyncio
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

import aiohttp
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from interview_feishu import ChannelRoute, FeishuNotificationAdapter, NotificationWorker, send_private_notice
from interview_notifications import InterviewContext, NotificationService
from interview_session import Examiner, SessionStore


class SyntheticChannel:
    platform='feishu'
    is_running=True
    config={'app_id':'demo-app'}
    _domain='https://open.feishu.cn'
    async def _tenant_token(self,**kwargs): return 'synthetic-token-not-real'
    async def send_interview_notice(self,*args,**kwargs): return await send_private_notice(self,*args,**kwargs)


class Response:
    headers={'x-ogw-ratelimit-reset':'5'}
    def __init__(self,status,body): self.status=status; self.body=body
    async def __aenter__(self): return self
    async def __aexit__(self,*args): pass
    async def json(self,**kwargs): return self.body


async def main():
    print('离线飞书演示：合成身份、临时数据库、模拟 HTTP；不会发送真实消息。')
    now=[1000.0]; calls=[]
    responses=[Response(429,{'code':99991400}),Response(200,{'code':0,'data':{'message_id':'om_synthetic'}}),asyncio.TimeoutError()]
    class Session:
        def __init__(self,**kwargs): pass
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        def post(self,url,**kwargs):
            assert url=='https://open.feishu.cn/open-apis/im/v1/messages'
            calls.append(kwargs['json']['uuid'])
            response=responses.pop(0)
            if isinstance(response,Exception): raise response
            return response
    with tempfile.TemporaryDirectory(prefix='interview-feishu-demo-') as directory:
        sessions=SessionStore(Path(directory)/'demo.db',clock=lambda:now[0])
        actor=Examiner('demo-tenant','ou_demoexaminer','demo-app')
        sid=sessions.create_pending('demo-assistant','demo-tenant','demo-app')['session_id']
        sessions.bind_verified(sid,actor);sessions.configure(sid,actor,600);sessions.start(sid,actor)
        notifications=NotificationService(sessions,retry_base_s=2)
        context=InterviewContext(sid,'demo-assistant','demo-tenant')
        channel=SyntheticChannel()
        sender=FeishuNotificationAdapter([ChannelRoute('demo-tenant','demo-app','demo-channel')],lambda _:channel)
        worker=NotificationWorker(notifications,sender,poll_interval_s=0.05)
        def state(nid):
            with sessions._transaction() as db:
                return dict(db.execute('SELECT * FROM interview_notifications WHERE notification_id=?',(nid,)).fetchone())
        async def until(predicate):
            async def wait():
                while not predicate(): await asyncio.sleep(0.01)
            await asyncio.wait_for(wait(),2)
        with patch.object(aiohttp,'ClientSession',Session):
            try:
                help_id=notifications.submit(context,'HELP','demo-help')['notification_id']
                worker.start();await until(lambda:state(help_id)['attempts']==1 and state(help_id)['state']=='QUEUED')
                print('1. 求助已入队；模拟飞书限流，保留原编号，至少等待 5 秒。')
                now[0]=1005;await until(lambda:state(help_id)['state']=='SENT')
                assert calls[0]==calls[1] and state(help_id)['message_id']=='om_synthetic'
                print('2. 按原编号重试成功，保存模拟消息编号；这不代表考官已读。')
                review_id=notifications.submit(context,'REVIEW','demo-review')['notification_id']
                await until(lambda:state(review_id)['state']=='UNKNOWN')
                now[0]+=30;await asyncio.sleep(0.1)
                assert len(calls)==3
                print('3. 验收通知模拟网络超时，记为结果不确定，没有自动重复发送。')
            finally:
                await worker.stop()
    print('4. 消费者已停止，临时数据库已清理；未读取生产配置、密钥或真实账号。')


if __name__=='__main__': asyncio.run(main())
