"""Exercise the ACTUAL Channel classes with synthetic HTTP and disposable DBs.

No SDK/ROS startup, no production config, no network messages. Run standalone in
an environment with the test dependencies. Temporary cwd avoids loading .env.
"""
import asyncio
import os
from pathlib import Path
import sys
import tempfile
import time
import types
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))


def main():
    previous_cwd=Path.cwd()
    previous_db=os.environ.get('DB_PATH')
    with tempfile.TemporaryDirectory(prefix='interview-feishu-channel-') as directory:
        os.chdir(directory)
        os.environ['DB_PATH']=str(Path(directory)/'core.db')
        try:
            import aiohttp
            import config
            from channel.adapters.feishu import FeishuAdapter
            from channel.manager import ChannelManager
            from interview_feishu import from_config
            from interview_notifications import InterviewContext
            from interview_session import Examiner,SessionStore
            calls=[]
            class Response:
                status=200;headers={}
                async def __aenter__(self):return self
                async def __aexit__(self,*args):pass
                async def json(self,**kwargs):return {'code':0,'data':{'message_id':'om_actualadapterfixture'}}
            class HTTP:
                def __init__(self,**kwargs):pass
                async def __aenter__(self):return self
                async def __aexit__(self,*args):pass
                def post(self,url,**kwargs):
                    assert url=='https://open.feishu.cn/open-apis/im/v1/messages'
                    assert kwargs['params']=={'receive_id_type':'open_id'}
                    assert kwargs['json']['receive_id']=='ou_fixtureexaminer'
                    assert kwargs['allow_redirects'] is False
                    calls.append(kwargs['json']['uuid'])
                    return Response()
            async def exercise():
                async def inbound(_):raise AssertionError('unexpected inbound')
                channel=FeishuAdapter('fixture-channel','feishu',{'app_id':'fixture-app','app_secret':'synthetic-not-real'},inbound)
                channel._running=True
                channel._interview_token='synthetic-cached-token';channel._interview_token_expire=time.time()+600
                manager=ChannelManager();manager._adapters['fixture-channel']=channel
                sessions=SessionStore(Path(directory)/'interview.db')
                actor=Examiner('fixture-tenant','ou_fixtureexaminer','fixture-app')
                sid=sessions.create_pending('fixture-device','fixture-tenant','fixture-app')['session_id']
                sessions.bind_verified(sid,actor);sessions.configure(sid,actor,60);sessions.start(sid,actor)
                worker=from_config({'enabled':True,'routes':[{'tenant_id':'fixture-tenant','app_id':'fixture-app','channel_id':'fixture-channel'}]},
                                   types.SimpleNamespace(sessions=sessions),None,
                                   channel_configs=[{'id':'fixture-channel','platform':'feishu','enabled':True,'config':{'app_id':'fixture-app'}}],
                                   resolve=manager.get_adapter)
                context=InterviewContext(sid,'fixture-device','fixture-tenant')
                nid=worker.notifications.submit(context,'HELP','fixture-event')['notification_id']
                with patch.object(aiohttp,'ClientSession',HTTP):
                    try:
                        worker.start()
                        async def wait():
                            while worker.notifications.status(context,nid)['state']!='SENT':await asyncio.sleep(.01)
                        await asyncio.wait_for(wait(),2)
                    finally:await worker.stop()
                assert calls==[nid]
                with sessions._transaction() as db:
                    receipt=db.execute('SELECT message_id FROM interview_notifications WHERE notification_id=?',(nid,)).fetchone()[0]
                assert receipt=='om_actualadapterfixture'
                print('PASS: actual FeishuAdapter + ChannelManager + worker + SQLite receipt; synthetic HTTP only')
            try:
                asyncio.run(exercise())
            finally:
                connection=getattr(config._conn_local,'conn',None)
                if connection is not None:connection.close()
        finally:
            os.chdir(previous_cwd)
            if previous_db is None:os.environ.pop('DB_PATH',None)
            else:os.environ['DB_PATH']=previous_db


if __name__=='__main__':main()
