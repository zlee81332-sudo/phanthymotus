"""Feishu private-send contract and real SQLite worker, without live accounts.

HTTP fixtures patch aiohttp.ClientSession; no requests reach Feishu. Existing
adapter methods are AST-loaded to avoid Channel package startup/config side effects.
"""
import ast
import asyncio
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import AsyncMock, patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from interview_feishu import (ChannelRoute, FeishuNotificationAdapter, NotificationWorker,
                              NoticeRejected, NoticeUnavailable, from_config, send_private_notice)
from interview_notifications import InterviewContext, NotificationService, NotAccepted
from interview_session import Examiner, SessionStore
try:
    import aiohttp
    HTTP_AVAILABLE=True
except ImportError:
    HTTP_AVAILABLE=False


def adapter_method(name, namespace=None):
    tree=ast.parse((ROOT/'src/channel/adapters/feishu.py').read_text())
    cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='FeishuAdapter')
    method=next(n for n in cls.body if isinstance(n,ast.AsyncFunctionDef) and n.name==name)
    scope={} if namespace is None else namespace
    exec(compile(ast.Module(body=[method],type_ignores=[]),'<existing-feishu-method>','exec'),scope)
    return scope[name]


def adapter():
    obj=types.SimpleNamespace(is_running=True,platform='feishu',config={'app_id':'app-a'},
                              _domain='https://open.feishu.cn',_tenant_token=AsyncMock(return_value='synthetic-token'),
                              _token_expire=9999)
    obj.send_interview_notice=types.MethodType(adapter_method('send_interview_notice'),obj)
    return obj


class Response:
    def __init__(self, body, status=200, headers=None):
        self.body=body; self.status=status; self.headers=headers or {}
    async def __aenter__(self): return self
    async def __aexit__(self,*args): pass
    async def json(self,**kwargs):
        if isinstance(self.body,Exception): raise self.body
        return self.body


class Session:
    def __init__(self, calls, response, **kwargs):
        calls.append(('session',kwargs));self.calls=calls;self.response=response
    async def __aenter__(self): return self
    async def __aexit__(self,*args): pass
    def post(self,url,**kwargs):
        self.calls.append(('post',url,kwargs))
        if isinstance(self.response,Exception): raise self.response
        return self.response


@unittest.skipUnless(HTTP_AVAILABLE,'aiohttp test dependency is not installed')
class PrivateTransport(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self): self.adapter=adapter(); self.calls=[]
    async def send(self,body,status=200,headers=None):
        response=Response(body,status,headers)
        with patch.object(aiohttp,'ClientSession',side_effect=lambda **kw:Session(self.calls,response,**kw)):
            return await self.adapter.send_interview_notice('ou_examiner','synthetic notice','a'*32)

    async def test_actual_channel_classes_in_isolated_process(self):
        def run():
            return subprocess.run([sys.executable,'-W','error::ResourceWarning',str(ROOT/'tools/check_interview_feishu_channel.py')],
                                  text=True,capture_output=True,timeout=15)
        result=await asyncio.to_thread(run)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        self.assertIn('PASS: actual FeishuAdapter',result.stdout)
        self.assertNotIn('ResourceWarning',result.stderr)

    async def test_private_open_id_uuid_and_acceptance_id_without_chats_or_reply_context(self):
        self.assertEqual(await self.send({'code':0,'data':{'message_id':'om_synthetic'}}),'om_synthetic')
        session,post=self.calls
        self.assertTrue(session[1]['trust_env'])
        self.assertEqual(post[1],'https://open.feishu.cn/open-apis/im/v1/messages')
        self.assertEqual(post[2]['params'],{'receive_id_type':'open_id'})
        self.assertEqual(post[2]['json']['uuid'],'a'*32)
        self.assertEqual(post[2]['json']['receive_id'],'ou_examiner')
        self.assertEqual(json.loads(post[2]['json']['content']),{'text':'synthetic notice'})
        self.assertFalse(post[2]['allow_redirects'])
        self.adapter._tenant_token.assert_awaited_once_with(allow_redirects=False)

    async def test_explicit_rejection_is_classified_without_provider_message_leak(self):
        for code,retry in [(99991400,True),(230020,True),(230013,False),(99991672,False),(230034,False)]:
            with self.subTest(code=code),self.assertRaises(NoticeRejected) as ctx:
                await self.send({'code':code,'msg':'SYNTHETIC_PRIVATE_DETAIL'},400)
            self.assertEqual(ctx.exception.retryable,retry)
            self.assertNotIn('SYNTHETIC_PRIVATE_DETAIL',str(ctx.exception))

    async def test_expired_token_rejection_invalidates_existing_cache(self):
        with self.assertRaises(NoticeRejected): await self.send({'code':99991668},401)
        self.assertEqual(self.adapter._token_expire,0)

    async def test_rate_limit_delay_uses_longest_valid_header(self):
        with self.assertRaises(NoticeRejected) as ctx:
            await self.send({'code':99991400},429,{'Retry-After':'30','x-ogw-ratelimit-reset':'60'})
        self.assertEqual(ctx.exception.retry_after_s,60)

    async def test_5xx_redirect_unknown_and_being_sent_are_ambiguous(self):
        for status,code in [(503,99991400),(302,230013),(400,230049),(400,123456)]:
            with self.subTest(status=status,code=code),self.assertRaisesRegex(RuntimeError,'UNCONFIRMED'):
                await self.send({'code':code},status)

    async def test_malformed_success_never_becomes_sent(self):
        for body in [[],{'code':False},{'code':0},{'code':0,'data':[]},
                     {'code':0,'data':{'message_id':''}},ValueError('bad JSON')]:
            with self.subTest(body=type(body).__name__),self.assertRaises(Exception): await self.send(body)

    async def test_token_failure_does_not_post_message(self):
        self.adapter._tenant_token.side_effect=RuntimeError('synthetic secret')
        with patch.object(aiohttp,'ClientSession') as http,self.assertRaises(NoticeUnavailable):
            await self.adapter.send_interview_notice('ou_examiner','test','a'*32)
        http.assert_not_called()

    async def test_ids_domain_and_stopped_adapter_refused_before_network(self):
        for recipient,text,uuid in [('oc_group','test','a'*32),('ou_examiner','x'*4001,'a'*32),
                                    ('ou_examiner','test','bad-id')]:
            with self.assertRaises(NoticeRejected): await self.adapter.send_interview_notice(recipient,text,uuid)
        for domain,running in [('https://other.example',True),('https://open.feishu.cn',False)]:
            self.adapter._domain=domain;self.adapter.is_running=running
            with self.assertRaises(NoticeUnavailable): await self.adapter.send_interview_notice('ou_examiner','test','a'*32)
        self.adapter._tenant_token.assert_not_awaited()

    async def test_channel_stopped_or_app_changed_while_token_waits_never_posts(self):
        for stopped in [True,False]:
            self.adapter=adapter()
            async def token(**kwargs):
                if stopped: self.adapter.is_running=False
                else: self.adapter.config={'app_id':'wrong-app'}
                return 'synthetic-token'
            self.adapter._tenant_token=token
            with patch.object(aiohttp,'ClientSession') as http,self.assertRaises(NoticeUnavailable):
                await self.adapter.send_interview_notice('ou_examiner','test','a'*32,expected_app_id='app-a')
            http.assert_not_called()

    async def test_message_network_failure_is_not_explicit_rejection_or_retried(self):
        with patch.object(aiohttp,'ClientSession',side_effect=lambda **kw:Session(self.calls,asyncio.TimeoutError(),**kw)):
            with self.assertRaises(asyncio.TimeoutError): await self.adapter.send_interview_notice('ou_examiner','test','a'*32)
        self.assertEqual(len([c for c in self.calls if c[0]=='post']),1)

    async def test_existing_token_cache_honors_no_redirect_option_and_default_call(self):
        method=adapter_method('_tenant_token',{'asyncio':asyncio,'time':__import__('time'),'aiohttp':aiohttp,
                                             'FeishuError':RuntimeError})
        obj=types.SimpleNamespace(_token_lock=asyncio.Lock(),_token='',_token_expire=0,
                                  config={'app_id':'synthetic-app','app_secret':'synthetic-secret'},
                                  _domain='https://open.feishu.cn')
        response=Response({'code':0,'tenant_access_token':'synthetic-token','expire':7200})
        with patch.object(aiohttp,'ClientSession',side_effect=lambda **kw:Session(self.calls,response,**kw)):
            self.assertEqual(await method(obj,allow_redirects=False),'synthetic-token')
            self.assertEqual(await method(obj),'synthetic-token')  # Existing cached token, no new POST.
        posts=[c for c in self.calls if c[0]=='post']
        self.assertEqual(len(posts),1)
        self.assertFalse(posts[0][2]['allow_redirects'])


class NoticeWorker(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp=tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.path=Path(temp.name)/'test.db'; self.now=1000.0
        self.sessions=SessionStore(self.path,clock=lambda:self.now)
        self.actor=Examiner('tenant-a','ou_examiner','app-a')
        self.context=self.running('assistant-a')
        self.notifications=NotificationService(self.sessions,retry_base_s=2)
        self.channel=adapter(); self.channel.send_interview_notice=AsyncMock(return_value='om_accepted')
        self.channels={'feishu-a':self.channel}
        self.routes=[ChannelRoute('tenant-a','app-a','feishu-a')]
        self.sender=FeishuNotificationAdapter(self.routes,self.channels.get,timeout_s=0.2)
        self.worker=NotificationWorker(self.notifications,self.sender,poll_interval_s=0.05)
        self.addAsyncCleanup(self.worker.stop)

    def running(self,device):
        sid=self.sessions.create_pending(device,'tenant-a','app-a')['session_id']
        self.sessions.bind_verified(sid,self.actor);self.sessions.configure(sid,self.actor,3600)
        self.sessions.start(sid,self.actor)
        return InterviewContext(sid,device,'tenant-a')

    def submit(self,kind='HELP'): return self.notifications.submit(self.context,kind,kind+'-event')['notification_id']
    def row(self,nid):
        with self.sessions._transaction() as db:
            return dict(db.execute('SELECT * FROM interview_notifications WHERE notification_id=?',(nid,)).fetchone())
    async def dispatch(self): await self.notifications.dispatch(self.notifications.claim(),self.sender)
    async def until(self,predicate):
        async def wait():
            while not predicate(): await asyncio.sleep(0.01)
        await asyncio.wait_for(wait(),2)

    async def test_worker_delivers_help_review_and_persists_receipt(self):
        ids=[self.submit('HELP'),self.submit('REVIEW')]
        self.worker.start();await self.until(lambda:all(self.row(n)['state']=='SENT' for n in ids))
        self.assertTrue(all(self.row(n)['message_id']=='om_accepted' for n in ids))
        calls=self.channel.send_interview_notice.await_args_list
        self.assertEqual([call.args[0] for call in calls],['ou_examiner','ou_examiner'])
        self.assertTrue(all('剩余时间：3600 秒' in call.args[1] for call in calls))
        self.assertEqual({call.args[2] for call in calls},set(ids))

    async def test_known_rejection_retries_same_uuid_with_provider_lower_bound(self):
        nid=self.submit();self.channel.send_interview_notice.side_effect=NoticeRejected(retryable=True,retry_after_s=60)
        await self.dispatch()
        self.assertEqual(self.row(nid)['state'],'QUEUED'); self.assertEqual(self.row(nid)['next_attempt_at'],1060)
        self.now=1059;self.assertIsNone(self.notifications.claim())
        self.now=1060;self.channel.send_interview_notice.side_effect=None
        await self.dispatch()
        self.assertEqual(self.row(nid)['state'],'SENT')
        self.assertEqual([c.args[2] for c in self.channel.send_interview_notice.await_args_list],[nid,nid])

    async def test_permanent_rejection_stops_without_retry(self):
        nid=self.submit();self.channel.send_interview_notice.side_effect=NoticeRejected()
        await self.dispatch();self.assertEqual(self.row(nid)['state'],'FAILED')
        self.now+=100;self.assertIsNone(self.notifications.claim())

    async def test_timeout_becomes_unknown_and_never_automatically_repeats(self):
        nid=self.submit()
        async def hang(*args,**kwargs): await asyncio.Event().wait()
        self.channel.send_interview_notice.side_effect=hang
        await self.dispatch();self.assertEqual(self.row(nid)['state'],'UNKNOWN')
        self.now+=100;self.assertIsNone(self.notifications.claim())
        self.assertEqual(self.channel.send_interview_notice.await_count,1)

    async def test_missing_receipt_and_unexpected_error_are_unknown(self):
        nid=self.submit();self.channel.send_interview_notice.return_value=None
        await self.dispatch();self.assertEqual(self.row(nid)['state'],'UNKNOWN')
        second=self.submit('REVIEW');self.channel.send_interview_notice.side_effect=RuntimeError('synthetic provider detail')
        await self.dispatch();self.assertEqual(self.row(second)['state'],'UNKNOWN')

    async def test_mapped_app_change_or_unmapped_tenant_never_uses_other_channel(self):
        nid=self.submit();self.channel.config={'app_id':'other-app'}
        await self.dispatch();self.assertEqual(self.row(nid)['state'],'FAILED')
        self.channel.send_interview_notice.assert_not_awaited()
        self.sender.routes={('other-tenant','app-a'):'feishu-a'}
        second=self.submit('REVIEW');await self.dispatch();self.assertEqual(self.row(second)['state'],'FAILED')
        self.channel.send_interview_notice.assert_not_awaited()

    async def test_missing_channel_is_known_not_sent_then_lookup_follows_replacement(self):
        nid=self.submit();self.channels.clear();await self.dispatch()
        self.assertEqual(self.row(nid)['state'],'QUEUED')
        self.channels['feishu-a']=self.channel;self.now+=2;await self.dispatch()
        self.assertEqual(self.row(nid)['state'],'SENT')

    async def test_retry_limit_marks_failed(self):
        nid=self.submit();self.channel.send_interview_notice.side_effect=NoticeUnavailable()
        for _ in range(3): await self.dispatch();self.now+=10
        self.assertEqual(self.row(nid)['state'],'FAILED')
        self.assertEqual(self.row(nid)['attempts'],3)

    async def test_expired_or_ended_request_not_posted(self):
        nid=self.submit();self.sessions.end(self.context.session_id,self.actor)
        self.worker.start();await asyncio.sleep(0.08)
        self.assertEqual(self.row(nid)['state'],'CANCELLED')
        self.channel.send_interview_notice.assert_not_awaited()

    async def test_cancellation_during_send_records_unknown_before_shutdown_returns(self):
        nid=self.submit();started=asyncio.Event()
        async def hang(*args,**kwargs): started.set();await asyncio.Event().wait()
        self.channel.send_interview_notice.side_effect=hang
        self.worker.start();await asyncio.wait_for(started.wait(),2)
        await asyncio.gather(self.worker.stop(),self.worker.stop())
        self.assertEqual(self.row(nid)['state'],'UNKNOWN')
        self.assertIsNone(self.worker._task)
        with self.assertRaises(RuntimeError):self.worker.start()

    async def test_restart_consumes_existing_queue_but_not_old_unknown(self):
        old=self.submit();self.channel.send_interview_notice.side_effect=RuntimeError('uncertain')
        await self.dispatch();new=self.submit('REVIEW')
        self.channel.send_interview_notice.side_effect=None
        replacement=NotificationService(SessionStore(self.path,clock=lambda:self.now))
        worker=NotificationWorker(replacement,self.sender,poll_interval_s=0.05)
        self.addAsyncCleanup(worker.stop);worker.start()
        await self.until(lambda:self.row(new)['state']=='SENT')
        self.assertEqual(self.row(old)['state'],'UNKNOWN')
        self.assertEqual(self.channel.send_interview_notice.await_count,2)

    async def test_storage_failure_retried_without_private_error_log(self):
        original=self.notifications.claim;calls=0
        def fail_once():
            nonlocal calls
            calls+=1
            if calls==1: raise sqlite3.OperationalError('SYNTHETIC_PRIVATE_PATH')
            return original()
        nid=self.submit()
        with patch.object(self.notifications,'claim',side_effect=fail_once),self.assertLogs('interview_feishu',level='WARNING') as logs:
            self.worker.start();await self.until(lambda:self.row(nid)['state']=='SENT')
        self.assertEqual(self.worker.failures,1)
        self.assertNotIn('SYNTHETIC_PRIVATE_PATH',' '.join(logs.output))

    async def test_sqlite_claim_and_prepare_run_off_event_loop(self):
        main=threading.get_ident();seen=[];claim=self.notifications.claim;prepare=self.notifications._prepare
        def wrapped_claim():seen.append(threading.get_ident());return claim()
        def wrapped_prepare(arg):seen.append(threading.get_ident());return prepare(arg)
        nid=self.submit()
        with patch.object(self.notifications,'claim',side_effect=wrapped_claim),patch.object(self.notifications,'_prepare',side_effect=wrapped_prepare):
            self.worker.start();await self.until(lambda:self.row(nid)['state']=='SENT')
        self.assertTrue(seen);self.assertNotIn(main,seen)

    async def test_double_start_does_not_spawn_second_consumer(self):
        self.worker.start();task=self.worker._task;self.worker.start()
        self.assertIs(task,self.worker._task)

    async def test_factory_disabled_and_enabled_reuses_managed_channel_without_credentials(self):
        self.assertIsNone(from_config(None,None,None,channel_configs=[],resolve=None))
        self.assertIsNone(from_config({'enabled':False},None,None,channel_configs=[],resolve=None))
        service=types.SimpleNamespace(sessions=self.sessions)
        config={'enabled':True,'routes':[vars(self.routes[0])]}
        channels=[{'id':'feishu-a','platform':'feishu','enabled':True,'config':{'app_id':'app-a'}}]
        worker=from_config(config,service,None,channel_configs=channels,resolve=self.channels.get)
        self.addAsyncCleanup(worker.stop);self.assertEqual(worker.adapter.routes,self.sender.routes)
        for change in [{'enabled':False},{'platform':'other'},{'config':{'app_id':'wrong-app'}},
                       {'config':{'app_id':'app-a','domain':'https://other.example'}}]:
            with self.subTest(change=change),self.assertRaises(ValueError):
                from_config(config,service,None,channel_configs=[{**channels[0],**change}],resolve=self.channels.get)
        with self.assertRaises(ValueError):from_config(config,None,None,channel_configs=channels,resolve=self.channels.get)
        with self.assertRaises(ValueError):from_config({**config,'routes':config['routes']*2},service,None,channel_configs=channels,resolve=self.channels.get)
        with self.assertRaises(ValueError):from_config({**config,'send_timeout_s':30},service,None,channel_configs=channels,resolve=self.channels.get)
        for interval in [0,True,float('inf')]:
            with self.assertRaises(ValueError):NotificationWorker(self.notifications,self.sender,poll_interval_s=interval)
