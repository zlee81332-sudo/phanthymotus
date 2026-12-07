"""Loopback single HELP notice to an existing verified test examiner. No robot."""
import argparse
from contextlib import asynccontextmanager
import os
from pathlib import Path
import secrets
import sys

ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'src'))
from fastapi import FastAPI,HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse,JSONResponse
from pydantic import BaseModel,ConfigDict,Field,SecretStr
from interview_self_notice import SelfNoticeTest,read_binding,LiveCredentialAdapter
from interview_notifications import storage_call
from interview_session import SessionStore,SessionError


class SendBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    secret:SecretStr=Field(min_length=16,max_length=256)


def make_app(test,*,port=18681):
    cookie=secrets.token_urlsafe(32);origin=f'http://127.0.0.1:{port}'
    @asynccontextmanager
    async def lifespan(app):
        try:yield
        finally:await test.stop()
    app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
    @app.exception_handler(RequestValidationError)
    async def invalid(request,error):return JSONResponse({'detail':'Invalid test input'},status_code=422)
    @app.middleware('http')
    async def local(request,call_next):
        if request.headers.get('host')!=f'127.0.0.1:{port}' or not request.client or request.client.host!='127.0.0.1':
            return JSONResponse({'detail':'Localhost only'},status_code=403)
        if request.url.path.startswith('/api/'):
            if not secrets.compare_digest(request.cookies.get('notice_test',''),cookie):return JSONResponse({'detail':'Open test page first'},status_code=401)
            if request.method!='GET' and request.headers.get('origin')!=origin:return JSONResponse({'detail':'Same origin required'},status_code=403)
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        return response
    @app.get('/')
    def page():
        response=FileResponse(ROOT/'web/interview-self-notice.html');response.set_cookie('notice_test',cookie,httponly=True,samesite='strict');return response
    @app.get('/style.css')
    def style():return FileResponse(ROOT/'web/css/interview-management.css',media_type='text/css')
    @app.get('/notice.js')
    def script():return FileResponse(ROOT/'web/js/interview-self-notice.js',media_type='text/javascript')
    @app.get('/notice-errors.mjs')
    def errors():return FileResponse(ROOT/'web/js/interview-notice-errors.mjs',media_type='text/javascript')
    @app.get('/api/status')
    async def status():return await storage_call(test.status)
    @app.post('/api/check-token')
    async def check_token(body:SendBody):
        client=LiveCredentialAdapter(test.recipient.app_id,body.secret.get_secret_value())
        try:
            await client._tenant_token()
            granted=list(client.last_scopes)
            return {'ok':True,'scopes':granted,
                    'send_scope_granted':('im:message:send_as_bot' in granted) if granted else None}
        except Exception as error:
            return {'ok':False,'diagnostic':client.last_error or {'phase':'token','error_type':type(error).__name__}}
        finally:client.close()
    @app.post('/api/send')
    async def send(body:SendBody):
        try:return await test.begin(body.secret.get_secret_value())
        except SessionError as error:
            raise HTTPException(409,{'code':str(error),'diagnostic':test.status().get('diagnostic')}) from None
        except Exception:raise HTTPException(503,'Unable to start test; check saved status before retrying') from None
    return app


if __name__=='__main__':
    import uvicorn
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binding-db',type=Path,required=True);parser.add_argument('--session-id',required=True)
    parser.add_argument('--test-db',type=Path,required=True);parser.add_argument('--port',type=int,default=18681)
    args=parser.parse_args()
    recipient=read_binding(args.binding_db,args.session_id)
    if args.binding_db.resolve()==args.test_db.resolve():raise ValueError('test database must be separate from binding database')
    args.test_db.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
    if not args.test_db.exists():fd=os.open(args.test_db,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
    test=SelfNoticeTest(SessionStore(args.test_db),recipient)
    print(f'Local self-notice test: http://127.0.0.1:{args.port}/',flush=True)
    uvicorn.run(make_app(test,port=args.port),host='127.0.0.1',port=args.port,log_level='warning',access_log=False)
