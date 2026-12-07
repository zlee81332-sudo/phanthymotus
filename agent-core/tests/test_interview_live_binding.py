"""Private-message proposal + local admin confirmation. No real SDK connection."""
import asyncio
import copy
import importlib.util
from pathlib import Path
import sys
import tempfile
import types
import unittest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from interview_live_binding import LiveBindingAttempt,sdk_message
from interview_session import SessionError,SessionStore


def event(challenge,app_id='cli_test'):
    return types.SimpleNamespace(
        header=types.SimpleNamespace(app_id=app_id,event_type='im.message.receive_v1',tenant_key='tenant',event_id='event-1'),
        event=types.SimpleNamespace(sender=types.SimpleNamespace(sender_type='user',tenant_key='tenant',sender_id=types.SimpleNamespace(open_id='ou_examiner')),
            message=types.SimpleNamespace(chat_type='p2p',message_type='text',create_time='1000000',content='{"text":"绑定 '+challenge+'"}')))


class LiveBinding(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.now=1000.0;self.store=SessionStore(Path(temp.name)/'test.db',clock=lambda:self.now)
        self.attempt=LiveBindingAttempt(self.store,'cli_test',clock=lambda:self.now)
    def value(self):return sdk_message(event(self.attempt.challenge),'cli_test')

    def test_verified_private_challenge_only_proposes_identity_until_operator_confirms(self):
        self.assertTrue(self.attempt.accept_sdk_message(self.value()))
        with self.store._transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM interview_sessions').fetchone()[0],0)
        bound=self.attempt.confirm()
        self.assertTrue(bound['examiner_bound'])
        self.assertEqual(bound['state'],'PENDING_BIND')
        self.assertIsNone(bound['started_at'])
        with self.store._transaction() as db:
            row=self.store._get(db,bound['session_id'])
            self.assertEqual((row['tenant_id'],row['app_id'],row['examiner_ref']),('tenant','cli_test','ou_examiner'))
        self.assertIsNone(self.attempt.status()['challenge'])

    def test_actual_sdk_typed_event_is_compatible(self):
        try:
            import asyncio
            loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
            from lark_oapi.api.im.v1 import P2ImMessageReceiveV1
        except ImportError:
            self.skipTest('official SDK is not installed')
        finally:
            if 'loop' in locals():loop.close();asyncio.set_event_loop(None)
        data=P2ImMessageReceiveV1({'header':{'app_id':'cli_test','event_type':'im.message.receive_v1',
                                  'tenant_key':'tenant','event_id':'event-sdk'},
                                  'event':{'sender':{'sender_type':'user','tenant_key':'tenant','sender_id':{'open_id':'ou_examiner'}},
                                           'message':{'chat_type':'p2p','message_type':'text','create_time':'1000000',
                                                      'content':'{"text":"绑定 '+self.attempt.challenge+'"}'}}})
        self.assertTrue(self.attempt.accept_sdk_message(sdk_message(data,'cli_test')))

    def test_confirm_without_identity_rejected(self):
        with self.assertRaisesRegex(SessionError,'NO_VERIFIED_IDENTITY'):self.attempt.confirm()

    def test_repeat_confirm_is_idempotent(self):
        self.attempt.accept_sdk_message(self.value())
        first=self.attempt.confirm();self.assertEqual(self.attempt.confirm(),first)
        with self.store._transaction() as db:self.assertEqual(db.execute('SELECT count(*) FROM interview_sessions').fetchone()[0],1)

    def test_wrong_app_challenge_sender_and_old_message_rejected(self):
        base=self.value()
        for changes in [{'app_id':'cli_wrong'},{'challenge':'z'*32},{'challenge':'非英文'},
                        {'open_id':'oc_group'},{'occurred_at':900},{'occurred_at':float('nan')},
                        {'tenant_id':''},{'extra':'injected'}]:
            with self.subTest(changes=changes):self.assertFalse(self.attempt.accept_sdk_message({**base,**changes}))
        self.assertIsNone(self.attempt.proposal)

    def test_expiry_and_renewal_invalidates_old_nonce_and_proposal(self):
        old=self.value();self.now=1600
        self.assertFalse(self.attempt.accept_sdk_message(old))
        with self.assertRaisesRegex(SessionError,'CHALLENGE_EXPIRED'):self.attempt.confirm()
        self.attempt.renew();self.assertFalse(self.attempt.accept_sdk_message(old))
        value=self.value();value['occurred_at']=self.now
        self.assertTrue(self.attempt.accept_sdk_message(value))
        self.attempt.renew();self.assertIsNone(self.attempt.proposal)

    def test_second_identity_does_not_replace_first(self):
        first=self.value();self.attempt.accept_sdk_message(first)
        self.assertTrue(self.attempt.accept_sdk_message(first))
        self.assertFalse(self.attempt.accept_sdk_message({**first,'open_id':'ou_other','event_id':'event-2'}))
        self.assertEqual(self.attempt.proposal['open_id'],'ou_examiner')

    def test_sdk_scope_requires_same_app_tenant_private_user_text(self):
        for field,value in [('app_id','cli_wrong'),('event_type','other')]:
            data=event(self.attempt.challenge);setattr(data.header,field,value)
            with self.assertRaises(ValueError):sdk_message(data,'cli_test')
        for obj,field,value in [('sender','sender_type','app'),('sender','tenant_key','other'),
                                ('message','chat_type','group'),('message','message_type','image')]:
            data=event(self.attempt.challenge);setattr(getattr(data.event,obj),field,value)
            with self.assertRaises(ValueError):sdk_message(data,'cli_test')

    def test_sdk_does_not_forward_unrelated_text_or_identity_from_message(self):
        data=event(self.attempt.challenge);data.event.message.content='{"text":"hi","open_id":"ou_forged"}'
        with self.assertRaises(ValueError):sdk_message(data,'cli_test')
        data=event(self.attempt.challenge);data.event.message.content=data.event.message.content[:-1]+',"open_id":"ou_forged"}'
        self.assertEqual(sdk_message(data,'cli_test')['open_id'],'ou_examiner')

    def test_external_sender_allowed_only_in_roster_mode(self):
        data=event(self.attempt.challenge);data.event.sender.tenant_key='tenant_external'
        with self.assertRaises(ValueError):sdk_message(data,'cli_test')
        value=sdk_message(data,'cli_test',allow_external=True)
        self.assertTrue(value['external']);self.assertEqual(value['sender_tenant'],'tenant_external')
        self.assertEqual(value['tenant_id'],'tenant')
        same=event(self.attempt.challenge)
        self.assertFalse(sdk_message(same,'cli_test',allow_external=True)['external'])

    def test_short_binding_code_is_forwarded_but_not_a_session_challenge(self):
        value=sdk_message(event('shortcode123'),'cli_test')
        self.assertEqual(value['challenge'],'shortcode123')
        self.assertFalse(self.attempt.accept_sdk_message(value))

    def test_missing_sender_tenant_rejected_even_for_external_mode(self):
        data=event(self.attempt.challenge);del data.event.sender.tenant_key
        with self.assertRaises(ValueError):sdk_message(data,'cli_test',allow_external=True)

    def test_status_hides_full_provider_identity_and_never_stores_plain_challenge(self):
        self.attempt.accept_sdk_message(self.value());status=self.attempt.status()
        self.assertNotIn('ou_examiner',str(status))
        self.assertNotIn('challenge',self.attempt.proposal)
        self.attempt.confirm()
        with self.store._transaction() as db:
            columns=[r['name'] for r in db.execute('PRAGMA table_info(interview_management_requests)')]
            self.assertNotIn('token',columns)


try:
    from fastapi.testclient import TestClient
    sys.path.insert(0,str(ROOT/'tools'))
    from test_interview_feishu_live import make_app
    AVAILABLE=True
except ImportError:AVAILABLE=False


@unittest.skipUnless(AVAILABLE,'FastAPI/httpx dependencies required')
class LocalBindingHTTP(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory();self.addCleanup(temp.cleanup)
        self.attempt=LiveBindingAttempt(SessionStore(Path(temp.name)/'test.db'),'cli_test',clock=lambda:1000)
        class Bridge:
            connection='DISCONNECTED'
            lock=asyncio.Lock()
            async def connect(self,secret):self.connection='CONNECTING'
            async def stop(self):pass
        self.bridge=Bridge()
        self.client=TestClient(make_app(self.attempt,bridge=self.bridge),base_url='http://127.0.0.1:18680',client=('127.0.0.1',50000))
        self.addCleanup(self.client.close)
        self.origin={'Origin':'http://127.0.0.1:18680'}

    def test_requires_localhost_cookie_and_same_origin(self):
        self.assertEqual(self.client.get('/api/status').status_code,401)
        response=self.client.get('/');self.assertEqual(response.status_code,200)
        self.assertIn('httponly',response.headers['set-cookie'].lower())
        self.assertEqual(self.client.get('/api/status').status_code,200)
        self.assertEqual(self.client.post('/api/connect',json={'secret':'synthetic-secret-123'}).status_code,403)
        self.assertEqual(self.client.post('/api/connect',json={'secret':'synthetic-secret-123'},headers={'Origin':'https://other.example'}).status_code,403)
        self.assertEqual(self.client.get('/',headers={'Host':'other.example'}).status_code,403)

    def test_secret_not_reflected_on_validation_failure_and_responses_not_cached(self):
        self.client.get('/')
        response=self.client.post('/api/connect',json={'secret':'short-secret'},headers=self.origin)
        self.assertEqual(response.status_code,422);self.assertNotIn('short-secret',response.text)
        response=self.client.post('/api/connect',json={'secret':'synthetic-secret-123'},headers=self.origin)
        self.assertEqual(response.status_code,200)
        self.assertNotIn('synthetic-secret',response.text)
        self.assertEqual(response.headers['cache-control'],'no-store')

    def test_no_http_event_injection_or_hand_filled_identity(self):
        self.client.get('/')
        self.assertEqual(self.client.post('/api/event',json={},headers=self.origin).status_code,404)
        self.assertEqual(self.client.post('/api/confirm',json={'open_id':'ou_forged'},headers=self.origin).status_code,422)
        self.assertEqual(self.client.post('/api/confirm',json={},headers=self.origin).status_code,409)

    def test_operator_can_confirm_only_sdk_proposed_identity_and_repeat(self):
        self.client.get('/')
        self.attempt.accept_sdk_message(sdk_message(event(self.attempt.challenge),'cli_test'))
        result=self.client.post('/api/confirm',json={},headers=self.origin)
        self.assertEqual(result.status_code,200)
        repeated=self.client.post('/api/confirm',json={},headers=self.origin)
        self.assertEqual(result.json()['session']['session_id'],repeated.json()['session']['session_id'])
        self.assertTrue(self.client.get('/api/status').json()['bound']['examiner_bound'])

    def test_local_renewal_discards_pending_identity(self):
        self.client.get('/')
        self.attempt.accept_sdk_message(sdk_message(event(self.attempt.challenge),'cli_test'))
        self.assertEqual(self.client.post('/api/renew',json={},headers=self.origin).status_code,200)
        self.assertFalse(self.client.get('/api/status').json()['identity_received'])
