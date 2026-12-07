"""One explicit live-test request; fixtures never send to real accounts."""
import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
import tempfile
import types
import unittest
from unittest.mock import AsyncMock,patch

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'src'))
from interview_self_notice import BoundRecipient,LiveCredentialAdapter,SelfNoticeTest,read_binding
from interview_notifications import Accepted
from interview_session import Examiner,SessionStore
from test_interview_feishu import HTTP_AVAILABLE,Response,Session


class NoticeTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.directory=Path(temp.name)
        self.source=SessionStore(self.directory/'binding.db')
        sid=self.source.create_pending('assistant-local-test','tenant','cli_test')['session_id']
        self.source.bind_verified(sid,Examiner('tenant','ou_examiner','cli_test'))
        self.recipient=read_binding(self.source.path,sid)
        self.database=self.directory/'notice.db';self.store=SessionStore(self.database)
        self.sent=[];self.clients=[]
        def client_factory(app_id,secret):
            client=types.SimpleNamespace(config={'app_id':app_id},platform='feishu',is_running=True,_domain='https://open.feishu.cn')
            async def send(*args,**kwargs):self.sent.append((args,kwargs));return 'om_fixture'
            client.send_interview_notice=send
            def close():client.is_running=False
            client.close=close;self.clients.append(client);return client
        self.test=SelfNoticeTest(self.store,self.recipient,client_factory=client_factory,poll_interval_s=0.05)
        self.addAsyncCleanup(self.test.stop)

    async def until_done(self):
        await asyncio.wait_for(self.test.monitor,2)

    async def test_bound_recipient_comes_from_read_only_source(self):
        self.assertEqual(self.recipient.open_id,'ou_examiner')
        self.assertEqual(self.recipient.app_id,'cli_test')
        self.assertNotIn('ou_examiner',repr(self.recipient))
        with self.assertRaises(ValueError):read_binding(self.source.path,'missing')

    async def test_uses_separate_scene_queue_fixed_help_and_saves_receipt(self):
        original=self.source.status(self.recipient.source_session)
        await self.test.begin('synthetic-secret-123');await self.until_done()
        result=self.test.status()
        self.assertEqual(result['notification']['state'],'SENT')
        self.assertTrue(result['provider_receipt_saved']);self.assertEqual(result['scene_state'],'ENDED')
        self.assertEqual(self.sent[0][0][0],'ou_examiner')
        self.assertIn('考生请求帮助',self.sent[0][0][1])
        self.assertEqual(self.source.status(self.recipient.source_session),original)
        self.assertFalse(self.clients[0].is_running)
        self.assertNotIn(b'synthetic-secret-123',self.database.read_bytes())

    async def test_double_submit_and_restart_never_send_second_message(self):
        await asyncio.gather(self.test.begin('synthetic-secret-123'),self.test.begin('synthetic-secret-123'))
        await self.until_done();await self.test.begin('different-synthetic-secret')
        self.assertEqual(len(self.sent),1)
        replacement=SelfNoticeTest(SessionStore(self.database),self.recipient,client_factory=lambda *args:self.fail('must not create new client'))
        self.addAsyncCleanup(replacement.stop)
        state=await replacement.begin('synthetic-secret-123')
        self.assertEqual(state['notification']['state'],'SENT')
        self.assertEqual(len(self.sent),1)

    async def test_unknown_result_stops_and_ends_without_retry(self):
        original=self.test.client_factory
        def factory(*args):
            client=original(*args)
            async def unknown(*args,**kw):self.sent.append((args,kw));raise asyncio.TimeoutError()
            client.send_interview_notice=unknown;return client
        self.test.client_factory=factory
        await self.test.begin('synthetic-secret-123');await self.until_done()
        self.assertEqual(self.test.status()['notification']['state'],'UNKNOWN')
        self.assertEqual(self.test.status()['scene_state'],'ENDED')
        await self.test.begin('synthetic-secret-123');self.assertEqual(len(self.sent),1)

    async def test_authentication_failure_creates_no_scene_or_notice(self):
        original=self.test.client_factory
        def factory(*args):
            client=original(*args);client._tenant_token=AsyncMock(side_effect=RuntimeError('synthetic credential error'))
            client.last_error={'phase':'token','code':21001};return client
        self.test.client_factory=factory
        with self.assertRaisesRegex(ValueError,'TEST_AUTHENTICATION_FAILED'):await self.test.begin('synthetic-secret-123')
        self.assertIsNone(self.test.status()['notification'])
        self.assertFalse(self.clients[0].is_running)
        with self.store._transaction() as db:self.assertEqual(db.execute('SELECT count(*) FROM interview_sessions').fetchone()[0],0)
        self.assertEqual(self.sent,[])

    async def test_corrected_credentials_can_retry_after_auth_failure(self):
        original=self.test.client_factory
        def invalid(*args):
            client=original(*args);client._tenant_token=AsyncMock(side_effect=RuntimeError('auth rejected'));return client
        self.test.client_factory=invalid
        with self.assertRaises(ValueError):await self.test.begin('synthetic-secret-123')
        self.test.client_factory=original
        await self.test.begin('synthetic-corrected-secret');await self.until_done()
        self.assertEqual(self.test.status()['notification']['state'],'SENT')
        self.assertEqual(len(self.sent),1)

    async def test_missing_send_scope_blocks_scene_before_any_send(self):
        original=self.test.client_factory
        def factory(*args):
            client=original(*args)
            async def token(**kwargs):return 'synthetic-token'
            client._tenant_token=token;client.last_scopes=('im:message.p2p_msg:readonly',);return client
        self.test.client_factory=factory
        with self.assertRaisesRegex(ValueError,'TEST_SEND_SCOPE_MISSING'):await self.test.begin('synthetic-secret-123')
        self.assertIsNone(self.test.status()['notification'])
        self.assertFalse(self.clients[0].is_running)
        with self.store._transaction() as db:self.assertEqual(db.execute('SELECT count(*) FROM interview_sessions').fetchone()[0],0)
        self.assertEqual(self.sent,[])

    async def test_cancel_authentication_clears_secret_without_creating_scene(self):
        entered=asyncio.Event();original=self.test.client_factory
        def factory(*args):
            client=original(*args)
            async def token(**kwargs):entered.set();await asyncio.Event().wait()
            client._tenant_token=token;return client
        self.test.client_factory=factory
        begin=asyncio.create_task(self.test.begin('synthetic-secret-123'))
        await asyncio.wait_for(entered.wait(),2);begin.cancel()
        with self.assertRaises(asyncio.CancelledError):await begin
        self.assertFalse(self.clients[0].is_running)
        self.assertIsNone(self.test.status()['notification'])

    async def test_stop_during_auth_cannot_start_background_send_after_stop(self):
        entered=asyncio.Event();release=asyncio.Event();original=self.test.client_factory
        def factory(*args):
            client=original(*args)
            async def token(**kwargs):entered.set();await release.wait();return 'synthetic-token'
            client._tenant_token=token;return client
        self.test.client_factory=factory
        begin=asyncio.create_task(self.test.begin('synthetic-secret-123'))
        await asyncio.wait_for(entered.wait(),2)
        stop=asyncio.create_task(self.test.stop());await asyncio.sleep(0);release.set()
        with self.assertRaises(RuntimeError):await begin
        await stop
        self.assertIsNone(self.test.status()['notification'])
        self.assertEqual(self.sent,[])

    async def test_other_identity_in_existing_test_database_refused(self):
        sid=self.store.create_pending('assistant-notice-test','other','cli_other')['session_id']
        with self.assertRaises(ValueError):SelfNoticeTest(self.store,self.recipient)
        self.assertEqual(self.store.status(sid)['state'],'PENDING_BIND')

    async def test_close_during_send_marks_unknown_and_cleans_memory(self):
        started=asyncio.Event();original=self.test.client_factory
        def factory(*args):
            client=original(*args)
            async def blocked(*a,**kw):started.set();await asyncio.Event().wait()
            client.send_interview_notice=blocked;return client
        self.test.client_factory=factory
        await self.test.begin('synthetic-secret-123');await asyncio.wait_for(started.wait(),2)
        await self.test.stop()
        self.assertEqual(self.test.status()['notification']['state'],'UNKNOWN')
        self.assertEqual(self.test.status()['scene_state'],'ENDED')
        self.assertFalse(self.clients[0].is_running)


@unittest.skipUnless(HTTP_AVAILABLE,'aiohttp required')
class CredentialTransport(unittest.IsolatedAsyncioTestCase):
    async def test_token_uses_official_endpoint_without_redirect_and_caches(self):
        import aiohttp
        calls=[];response=Response({'code':0,'access_token':'synthetic-token','expires_in':7200,'token_type':'Bearer'})
        client=LiveCredentialAdapter('cli_test','synthetic-secret-123')
        with patch.object(aiohttp,'ClientSession',side_effect=lambda **kw:Session(calls,response,**kw)):
            self.assertEqual(await client._tenant_token(),'synthetic-token')
            self.assertEqual(await client._tenant_token(),'synthetic-token')
        posts=[call for call in calls if call[0]=='post'];self.assertEqual(len(posts),1)
        self.assertEqual(posts[0][1],'https://accounts.feishu.cn/oauth/v3/token')
        self.assertFalse(posts[0][2]['allow_redirects'])
        client.close();self.assertEqual((client._secret,client._token),('',''))

    async def test_test_label_added_before_production_send(self):
        client=LiveCredentialAdapter('cli_test','synthetic-secret-123')
        with patch('interview_self_notice.send_private_notice',new_callable=AsyncMock,return_value='om_fixture') as send:
            await client.send_interview_notice('ou_examiner','fixed help','a'*32,expected_app_id='cli_test')
        self.assertIn('【测试通知】',send.await_args.args[2])
        self.assertIn('无需到场处理',send.await_args.args[2])
        self.assertEqual(send.await_args.args[1],'ou_examiner')
        client.close()

    async def test_bad_token_response_never_cached(self):
        import aiohttp
        for body in [{'code':False},{'code':0},{'code':0,'access_token':'x','expires_in':0,'token_type':'Bearer'}]:
            client=LiveCredentialAdapter('cli_test','synthetic-secret-123')
            with patch.object(aiohttp,'ClientSession',side_effect=lambda **kw:Session([],Response(body),**kw)):
                with self.assertRaises(Exception):await client._tenant_token()
            self.assertEqual(client._token,'');client.close()


try:
    from fastapi.testclient import TestClient
    sys.path.insert(0,str(ROOT/'tools'))
    from live_interview_self_notice import make_app
    AVAILABLE=True
except ImportError:AVAILABLE=False


@unittest.skipUnless(AVAILABLE,'FastAPI/httpx required')
class NoticeHTTP(unittest.TestCase):
    def setUp(self):
        self.test=types.SimpleNamespace(status=lambda:{'notification':None},begin=AsyncMock(return_value={'ok':True}),stop=AsyncMock())
        self.client=TestClient(make_app(self.test),base_url='http://127.0.0.1:18681',client=('127.0.0.1',50000))
        self.addCleanup(self.client.close);self.origin={'Origin':'http://127.0.0.1:18681'}
    def test_local_cookie_origin_required(self):
        self.assertEqual(self.client.get('/api/status').status_code,401)
        self.client.get('/')
        self.assertEqual(self.client.post('/api/send',json={'secret':'synthetic-secret-123'}).status_code,403)
        self.assertEqual(self.client.get('/',headers={'Host':'other.example'}).status_code,403)
    def test_no_recipient_or_text_injection(self):
        self.client.get('/')
        for key in ['open_id','text','session_id','kind']:
            response=self.client.post('/api/send',json={'secret':'synthetic-secret-123',key:'injected'},headers=self.origin)
            self.assertEqual(response.status_code,422);self.assertNotIn('synthetic-secret',response.text)
        self.test.begin.assert_not_awaited()
    def test_secret_validation_and_success_no_echo(self):
        self.client.get('/')
        response=self.client.post('/api/send',json={'secret':'short-secret'},headers=self.origin)
        self.assertEqual(response.status_code,422);self.assertNotIn('short-secret',response.text)
        response=self.client.post('/api/send',json={'secret':'synthetic-secret-123'},headers=self.origin)
        self.assertEqual(response.status_code,200);self.assertNotIn('synthetic-secret',response.text)
        self.assertEqual(response.headers['cache-control'],'no-store')
