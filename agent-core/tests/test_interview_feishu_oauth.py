"""Current official OAuth contract, including long JWTs and opt-in Channel path."""
import asyncio
import time
import unittest
from unittest.mock import patch

from test_interview_feishu import HTTP_AVAILABLE,Response,Session,adapter_method
from interview_feishu_oauth import request_tenant_token,TokenFailure


@unittest.skipUnless(HTTP_AVAILABLE,'aiohttp required')
class OAuthContract(unittest.IsolatedAsyncioTestCase):
    async def response(self,body,status=200,scope=None):
        import aiohttp
        self.calls=[]
        with patch.object(aiohttp,'ClientSession',side_effect=lambda **kw:Session(self.calls,Response(body,status),**kw)):
            return await request_tenant_token('cli_synthetic','synthetic-secret-123',scope)

    async def test_official_endpoint_form_body_and_new_response_fields(self):
        grant=await self.response({'code':0,'access_token':'synthetic-token','expires_in':7200,'token_type':'Bearer'})
        self.assertEqual(grant.access_token,'synthetic-token')
        self.assertEqual(grant.expires_in,7200)
        post=next(c for c in self.calls if c[0]=='post')
        self.assertEqual(post[1],'https://accounts.feishu.cn/oauth/v3/token')
        self.assertEqual(post[2]['data'],{'grant_type':'client_credentials','client_id':'cli_synthetic','client_secret':'synthetic-secret-123'})
        self.assertNotIn('scope',post[2]['data']);self.assertNotIn('json',post[2]);self.assertNotIn('Authorization',post[2].get('headers',{}))
        self.assertFalse(post[2]['allow_redirects'])
        self.assertNotIn('synthetic-token',repr(grant))

    async def test_scope_param_remains_optional_and_effective_scopes_parsed(self):
        grant=await self.response({'code':0,'access_token':'synthetic-token','expires_in':7200,'token_type':'Bearer',
                                   'scope':'im:message:send_as_bot im:message.p2p_msg:readonly'},scope='im:message:send_as_bot')
        post=next(c for c in self.calls if c[0]=='post')
        self.assertEqual(post[2]['data']['scope'],'im:message:send_as_bot')
        self.assertEqual(grant.scopes,('im:message:send_as_bot','im:message.p2p_msg:readonly'))
        plain=await self.response({'code':0,'access_token':'synthetic-token','expires_in':7200,'token_type':'Bearer'})
        self.assertEqual(plain.scopes,())

    async def test_long_token_not_truncated(self):
        token='eyJ'+('a'*6000)
        grant=await self.response({'code':0,'access_token':token,'expires_in':3600,'token_type':'Bearer'})
        self.assertEqual(grant.access_token,token)

    async def test_legacy_response_not_misread_as_oauth_success(self):
        with self.assertRaises(TokenFailure):await self.response({'code':0,'tenant_access_token':'old','expire':7200})

    async def test_error_is_safe_and_not_guessed_as_bad_secret(self):
        with self.assertRaises(TokenFailure) as ctx:
            await self.response({'code':20069,'error':'unauthorized_client','error_description':'SYNTHETIC_PRIVATE_DETAIL'},400)
        self.assertEqual(ctx.exception.diagnostic['code'],20069)
        self.assertEqual(ctx.exception.diagnostic['error'],'unauthorized_client')
        self.assertNotIn('SYNTHETIC_PRIVATE_DETAIL',str(ctx.exception.diagnostic))

    async def test_ambiguous_or_malformed_success_never_returns_token(self):
        for change,status in [({'code':False},200),({'expires_in':0},200),({'token_type':'Other'},200),({'access_token':'bad\r\nheader'},200),({},302),({},503)]:
            body={'code':0,'access_token':'synthetic-token','expires_in':7200,'token_type':'Bearer',**change}
            with self.subTest(change=change,status=status),self.assertRaises(TokenFailure):await self.response(body,status)

    async def test_real_channel_private_token_method_uses_new_exchange_and_cache(self):
        import types
        method=adapter_method('_interview_tenant_token',{'time':time})
        obj=types.SimpleNamespace(_token='general-channel-token',_token_expire=time.time()+600,_interview_token='',_interview_token_expire=0,_token_lock=asyncio.Lock(),config={'app_id':'cli_synthetic','app_secret':'synthetic-secret-123'})
        from interview_feishu_oauth import TokenGrant
        from unittest.mock import AsyncMock
        with patch('interview_feishu_oauth.request_tenant_token',new_callable=AsyncMock,return_value=TokenGrant('synthetic-token',7200)) as exchange:
            self.assertEqual(await method(obj),'synthetic-token');self.assertEqual(await method(obj),'synthetic-token')
            exchange.assert_awaited_once_with('cli_synthetic','synthetic-secret-123')
            self.assertEqual(obj._token,'general-channel-token')
