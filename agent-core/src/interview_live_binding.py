"""Local operator-assisted binding test, fed ONLY by an authenticated SDK child.

A private-message challenge proposes an identity. The local operator must confirm
it before management creates/binds a test scene. No public event-ingestion API.
"""
import hashlib
import hmac
import json
import math
import re
import secrets
import time

from interview_management import ManagementService, OperatorRegistry
from interview_session import SessionError


def sdk_message(data, app_id, *, allow_external=False):
    """Called from SDK long-connection callback; JSON parsing alone isn't trust."""
    header=data.header; event=data.event; sender=event.sender; message=event.message
    if (header.app_id!=app_id or header.event_type!='im.message.receive_v1'
            or sender.sender_type!='user' or message.chat_type!='p2p' or message.message_type!='text'):
        raise ValueError('invalid binding event scope')
    tenant=header.tenant_key
    sender_tenant=getattr(sender,'tenant_key',None)
    if (not isinstance(tenant,str) or not 1<=len(tenant)<=256
            or not isinstance(sender_tenant,str) or not 1<=len(sender_tenant)<=256
            or (not allow_external and sender_tenant!=tenant)):
        raise ValueError('invalid binding tenant')
    open_id=sender.sender_id.open_id
    if not isinstance(open_id,str) or not re.fullmatch(r'ou_[A-Za-z0-9_-]{1,128}',open_id):
        raise ValueError('invalid binding sender')
    if not isinstance(message.content,str) or len(message.content)>1024:raise ValueError('invalid content')
    content=json.loads(message.content)
    text=content.get('text') if isinstance(content,dict) else None
    if not isinstance(text,str) or not re.fullmatch(r'绑定 [A-Za-z0-9_-]{8,64}',text.strip()):
        raise ValueError('not a binding challenge')
    occurred=float(message.create_time)/1000
    if not math.isfinite(occurred):raise ValueError('invalid event time')
    if not isinstance(header.event_id,str) or not 1<=len(header.event_id)<=256:
        raise ValueError('invalid event identity')
    result=dict(app_id=app_id,tenant_id=tenant,open_id=open_id,event_id=header.event_id,
                occurred_at=occurred,challenge=text.strip()[3:])
    if allow_external:
        result['sender_tenant']=sender_tenant
        result['external']=sender_tenant!=tenant
    return result


class LiveBindingAttempt:
    def __init__(self, sessions, app_id, *, clock=time.time, ttl_s=600):
        if not isinstance(app_id,str) or not re.fullmatch(r'cli_[A-Za-z0-9]+',app_id):
            raise ValueError('invalid app ID')
        self.sessions=sessions;self.app_id=app_id;self.clock=clock
        self.challenge=secrets.token_urlsafe(24)
        self.created_at=clock();self.expires_at=self.created_at+ttl_s
        self.proposal=None;self.bound=None
        self._service=None

    def renew(self):
        if self.bound is not None:raise SessionError('ALREADY_BOUND')
        self.challenge=secrets.token_urlsafe(24)
        self.created_at=self.clock();self.expires_at=self.created_at+600
        self.proposal=None

    def accept_sdk_message(self, value):
        """Internal trusted child pipe only, never called from a HTTP body."""
        if self.bound is not None or self.clock()>=self.expires_at:
            return False
        if not isinstance(value,dict) or set(value)!={'app_id','tenant_id','open_id','event_id','occurred_at','challenge'}:
            return False
        if (value['app_id']!=self.app_id or not isinstance(value['challenge'],str)
                or not re.fullmatch(r'[A-Za-z0-9_-]{32}',value['challenge'])
                or not hmac.compare_digest(value['challenge'],self.challenge)
                or type(value['occurred_at']) not in (int,float) or not math.isfinite(value['occurred_at'])
                or not self.created_at-5<=value['occurred_at']<=self.clock()+30
                or any(not isinstance(value[k],str) or not 1<=len(value[k])<=256 for k in ['tenant_id','open_id','event_id'])
                or not re.fullmatch(r'ou_[A-Za-z0-9_-]{1,128}',value['open_id'])):
            return False
        if self.proposal is not None:
            return self.proposal['event_id']==value['event_id'] and self.proposal['open_id']==value['open_id']
        self.proposal={k:v for k,v in value.items() if k!='challenge'}
        return True

    def confirm(self):
        if self.bound is not None:return self.bound
        if self.clock()>=self.expires_at:raise SessionError('CHALLENGE_EXPIRED')
        if self.proposal is None:raise SessionError('NO_VERIFIED_IDENTITY')
        p=self.proposal
        # Operator-approved identity comes only from the authenticated SDK event.
        records=[]
        for role,ref in [('admin',''),('examiner',p['open_id'])]:
            records.append(dict(principal_id='local-test-'+role,role=role,tenant_id=p['tenant_id'],
                                app_id=self.app_id,examiner_ref=ref,devices=['assistant-local-test'],
                                token_sha256=hashlib.sha256(secrets.token_bytes(32)).hexdigest()))
        registry=OperatorRegistry(records)
        service=ManagementService(self.sessions,registry)
        admin=registry._by_id['local-test-admin']
        fingerprint=hashlib.sha256(self.challenge.encode()).hexdigest()
        created=service.command(admin,'CREATE',{'device_id':'assistant-local-test'},'create-'+fingerprint)
        bound=service.command(admin,'BIND',{'examiner_id':'local-test-examiner'},'bind-'+fingerprint,
                              created['session']['session_id'])
        self._service=service
        self.bound=bound['session'];self.challenge=''
        return self.bound

    def status(self):
        return dict(app_id=self.app_id,challenge=None if self.bound else '绑定 '+self.challenge,
                    expires_at=self.expires_at,expired=self.clock()>=self.expires_at,
                    identity_received=self.proposal is not None,
                    identity_suffix=self.proposal['open_id'][-6:] if self.proposal else None,
                    bound=self.bound)
