"""Single-recipient live notice test from an already verified local binding.

Uses a separate test database and the production outbox/Feishu sender. No robot,
new SDK connection, arbitrary recipient/body input or credential persistence.
"""
import asyncio
from contextlib import closing
from dataclasses import dataclass,field
import hashlib
import json
import re
import secrets
import sqlite3
import time

from interview_feishu import (ChannelRoute,FeishuNotificationAdapter,NotificationWorker,send_private_notice)
from interview_management import ManagementService,OperatorRegistry
from interview_notifications import InterviewContext,NotificationService,storage_call
from interview_session import SessionError


@dataclass(frozen=True)
class BoundRecipient:
    app_id:str
    tenant_id:str=field(repr=False)
    open_id:str=field(repr=False)
    source_session:str


def read_binding(path,session_id):
    with closing(sqlite3.connect('file:'+str(path)+'?mode=ro',uri=True)) as db:
        db.row_factory=sqlite3.Row
        row=db.execute('SELECT * FROM interview_sessions WHERE session_id=?',(session_id,)).fetchone()
        if (row is None or row['device_id']!='assistant-local-test' or not row['tenant_id']
                or row['examiner_app_id']!=row['app_id'] or not row['app_id'].startswith('cli_')
                or not isinstance(row['examiner_ref'],str) or not re.fullmatch(r'ou_[A-Za-z0-9_-]+',row['examiner_ref'])):
            raise ValueError('a verified local test binding is required')
        return BoundRecipient(row['app_id'],row['tenant_id'],row['examiner_ref'],session_id)


class LiveCredentialAdapter:
    """REST-only test client; secret/token live in memory until the test closes."""
    platform='feishu'
    _domain='https://open.feishu.cn'
    def __init__(self,app_id,secret):
        self.config={'app_id':app_id};self._secret=secret;self._token='';self._token_expire=0
        self._token_lock=asyncio.Lock();self.is_running=True;self.last_error=None
    async def _tenant_token(self,*,allow_redirects=False):
        import aiohttp
        async with self._token_lock:
            if self._token and time.monotonic()<self._token_expire:return self._token
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10),trust_env=True) as client:
                async with client.post(self._domain+'/open-apis/auth/v3/tenant_access_token/internal',
                           json={'app_id':self.config['app_id'],'app_secret':self._secret},allow_redirects=False) as response:
                    body=await response.json(content_type=None)
                    if (response.status!=200 or not isinstance(body,dict) or type(body.get('code')) is not int
                            or body['code']!=0 or not isinstance(body.get('tenant_access_token'),str)
                            or not body['tenant_access_token'] or type(body.get('expire')) is not int or body['expire']<=0):
                        self.last_error={'phase':'token','http_status':response.status,
                                         'code':body.get('code') if isinstance(body,dict) and type(body.get('code')) is int else None,
                                         'has_token':bool(body.get('tenant_access_token')) if isinstance(body,dict) else False,
                                         'expiry_type':type(body.get('expire')).__name__ if isinstance(body,dict) else 'missing'}
                        raise RuntimeError('TEST_TOKEN_UNAVAILABLE')
                    self._token=body['tenant_access_token'];self._token_expire=time.monotonic()+max(0,body['expire']-60)
                    return self._token
    async def send_interview_notice(self,open_id,text,notification_id,*,expected_app_id=None):
        text='【测试通知】\n这是面试助理求助通知测试，无需到场处理。\n'+text
        return await send_private_notice(self,open_id,text,notification_id,expected_app_id=expected_app_id)
    def close(self):
        self._secret='';self._token='';self.is_running=False


class SelfNoticeTest:
    def __init__(self,sessions,recipient,*,client_factory=LiveCredentialAdapter,poll_interval_s=0.2):
        self.sessions=sessions;self.recipient=recipient;self.client_factory=client_factory
        self.notifications=NotificationService(sessions)
        self.poll_interval_s=poll_interval_s;self.lock=asyncio.Lock();self.worker=None;self.monitor=None;self.client=None
        self.error=None;self._closed=False
        records=[]
        for role,ref in [('admin',''),('examiner',recipient.open_id)]:
            records.append(dict(principal_id='self-notice-'+role,role=role,tenant_id=recipient.tenant_id,
                           app_id=recipient.app_id,examiner_ref=ref,devices=['assistant-notice-test'],
                           token_sha256=hashlib.sha256(secrets.token_bytes(32)).hexdigest()))
        self.management=ManagementService(sessions,OperatorRegistry(records))
        self.admin=self.management.registry._by_id['self-notice-admin']
        self.examiner=self.management.registry._by_id['self-notice-examiner']
        self.key=hashlib.sha256((recipient.app_id+recipient.source_session).encode()).hexdigest()[:32]
        self.context=None;self.notification_id=None
        with sessions._transaction() as db:
            rows=db.execute('SELECT * FROM interview_sessions').fetchall()
            if any(r['tenant_id']!=recipient.tenant_id or r['app_id']!=recipient.app_id
                   or r['device_id']!='assistant-notice-test' or r['examiner_ref'] not in (None,recipient.open_id) for r in rows):
                raise ValueError('test database contains another binding')
            existing=db.execute('''SELECT r.notification_id,r.session_id FROM interview_notification_requests r
                                    WHERE r.request_id=?''',('self-help-'+self.key,)).fetchone()
            if existing is not None:
                self.notification_id=existing['notification_id']
                self.context=InterviewContext(existing['session_id'],'assistant-notice-test',recipient.tenant_id)

    def _prepare(self):
        def command(who,action,body,tag,sid=None):
            return self.management.command(who,action,body,tag+'-'+self.key,sid)
        sid=command(self.admin,'CREATE',{'device_id':'assistant-notice-test'},'create')['session']['session_id']
        command(self.admin,'BIND',{'examiner_id':'self-notice-examiner'},'bind',sid)
        command(self.examiner,'CONFIGURE',{'duration_s':300},'configure',sid)
        command(self.examiner,'START',{},'start',sid)
        self.context=InterviewContext(sid,'assistant-notice-test',self.recipient.tenant_id)
        self.notification_id=self.notifications.submit(self.context,'HELP','self-help-'+self.key)['notification_id']

    async def begin(self,secret):
        async with self.lock:
            if self._closed:raise RuntimeError('test closed')
            if self.worker is not None:return self.status()
            if self.notification_id is not None and self.status()['notification']['state'] in ('SENT','FAILED','UNKNOWN','CANCELLED'):
                await storage_call(self._end)
                return self.status()  # Survives page/server retries: no second message.
            self.client=self.client_factory(self.recipient.app_id,secret)
            # Authenticate before starting a scene or consuming send attempts.
            token=getattr(self.client,'_tenant_token',None)
            if token is not None:
                try:await asyncio.wait_for(token(allow_redirects=False),15)
                except asyncio.CancelledError:
                    self.client.close()
                    raise
                except Exception:
                    self.error='TEST_AUTHENTICATION_FAILED'
                    self.client.close()
                    raise SessionError('TEST_AUTHENTICATION_FAILED') from None
            if self._closed:
                self.client.close()
                raise RuntimeError('test closed')
            self.error=None
            try:
                if self.notification_id is None:await storage_call(self._prepare)
            except BaseException:
                self.client.close()
                raise
            sender=FeishuNotificationAdapter([ChannelRoute(self.recipient.tenant_id,self.recipient.app_id,'self-test')],
                                             lambda _:self.client)
            self.worker=NotificationWorker(self.notifications,sender,poll_interval_s=self.poll_interval_s)
            self.worker.start()
            async def monitor():
                try:
                    while True:
                        state=(await storage_call(self.status))['notification']['state']
                        if state in ('SENT','FAILED','UNKNOWN','CANCELLED'):break
                        await asyncio.sleep(self.poll_interval_s)
                    await self.worker.stop()
                    await storage_call(self._end)
                except Exception:
                    self.error='TEST_CLEANUP_UNCONFIRMED'
                finally:self.client.close()
            self.monitor=asyncio.create_task(monitor())
            return self.status()

    def _end(self):
        self.management.command(self.examiner,'END',{},'end-'+self.key,self.context.session_id)

    def status(self):
        notification=None;scene=None;receipt=False
        if self.notification_id is not None:
            with self.sessions._transaction() as db:
                row=db.execute('SELECT * FROM interview_notifications WHERE notification_id=?',(self.notification_id,)).fetchone()
                notification=self.notifications._public(row);receipt=bool(row['message_id'])
                scene=self.sessions._get(db,self.context.session_id)['state']
        return {'app_id':self.recipient.app_id,'recipient_suffix':self.recipient.open_id[-6:],
                'notification':notification,'provider_receipt_saved':receipt,'scene_state':scene,'error':self.error,
                'diagnostic':getattr(self.client,'last_error',None) if self.client is not None else None}

    async def stop(self):
        self._closed=True
        async with self.lock:
            if self.worker is not None:await self.worker.stop()
            if self.monitor is not None:
                self.monitor.cancel()
                try:await self.monitor
                except asyncio.CancelledError:pass
            if self.context is not None:await storage_call(self._end)
            if self.client is not None:self.client.close()
