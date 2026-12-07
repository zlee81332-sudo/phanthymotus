"""Current Feishu custom-app OAuth client-credentials token exchange.

No fallback to legacy authentication, redirects, raw errors or token logging.
Official contract: accounts.feishu.cn/oauth/v3/token (2026-10-14 documentation).
"""
from dataclasses import dataclass,field


@dataclass(frozen=True)
class TokenGrant:
    access_token:str=field(repr=False)
    expires_in:int


class TokenFailure(Exception):
    def __init__(self,diagnostic):
        super().__init__('FEISHU_OAUTH_FAILED')
        self.diagnostic=diagnostic


async def request_tenant_token(app_id,secret):
    import aiohttp
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10),trust_env=True) as client:
        async with client.post('https://accounts.feishu.cn/oauth/v3/token',
                        data={'grant_type':'client_credentials','client_id':app_id,'client_secret':secret,
                              'scope':'im:message:send_as_bot'},
                        allow_redirects=False) as response:
            body=await response.json(content_type=None)
            code=body.get('code') if isinstance(body,dict) else None
            token=body.get('access_token') if isinstance(body,dict) else None
            expiry=body.get('expires_in') if isinstance(body,dict) else None
            token_type=body.get('token_type') if isinstance(body,dict) else None
            if (response.status==200 and type(code) is int and code==0
                    and isinstance(token,str) and token and '\r' not in token and '\n' not in token
                    and type(expiry) is int and expiry>0 and isinstance(token_type,str)
                    and token_type.lower()=='bearer'):
                return TokenGrant(token,expiry)
            diagnostic={'phase':'oauth_token','http_status':response.status,
                        'code':code if type(code) is int else None,
                        'has_token':bool(token),'expiry_type':type(expiry).__name__}
            error=body.get('error') if isinstance(body,dict) else None
            if error in ('invalid_client','invalid_request','unauthorized_client','server_error',
                         'unsupported_grant_type','invalid_scope','temporarily_unavailable'):
                diagnostic['error']=error
            raise TokenFailure(diagnostic)
