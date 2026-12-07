"""Loopback-only, operator-confirmed REAL Feishu binding test (no robot needed).

Secret goes from local form to child stdin, never to disk, URLs, argv or logs.
Run standalone; does not import/start Core, Channels or a general Agent.
"""
import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import secrets
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from fastapi import FastAPI,HTTPException,Request
from fastapi.responses import FileResponse,JSONResponse
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel,ConfigDict,Field,SecretStr
from interview_live_binding import LiveBindingAttempt
from interview_notifications import storage_call
from interview_session import SessionError,SessionStore


class ConnectBody(BaseModel):
    model_config=ConfigDict(extra='forbid')
    secret:SecretStr=Field(min_length=16,max_length=256)


class EmptyBody(BaseModel):
    model_config=ConfigDict(extra='forbid')


class TestBridge:
    def __init__(self,attempt):
        self.attempt=attempt;self.process=None;self.reader=None;self.connection='DISCONNECTED'
        self.lock=asyncio.Lock()
    async def connect(self,secret):
        async with self.lock:
            if self.process is not None:raise HTTPException(409,'Stop the current connection before reconnecting')
            self.process=await asyncio.create_subprocess_exec(sys.executable,str(ROOT/'tools/interview_feishu_sdk_child.py'),
                         stdin=asyncio.subprocess.PIPE,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.DEVNULL,limit=8192)
            self.attempt.renew()
            self.connection='CONNECTING'
            self.process.stdin.write((json.dumps({'app_id':self.attempt.app_id,'secret':secret})+'\n').encode())
            await self.process.stdin.drain();self.process.stdin.close()
            async def read():
                try:
                    while line:=await self.process.stdout.readline():
                        try:value=json.loads(line)
                        except (ValueError,UnicodeError):continue
                        if value.get('type')=='connected':self.connection='CONNECTED'
                        elif value.get('type')=='reconnecting':self.connection='CONNECTING'
                        elif value.get('type')=='identity':self.attempt.accept_sdk_message(value.get('value'))
                        elif value.get('type')=='error':self.connection='ERROR'
                finally:
                    self.connection='STOPPED' if self.connection!='ERROR' else 'ERROR'
            self.reader=asyncio.create_task(read())
    async def stop(self):
        if self.process is not None and self.process.returncode is None:
            self.process.terminate()
            try:await asyncio.wait_for(self.process.wait(),5)
            except asyncio.TimeoutError:self.process.kill();await self.process.wait()
        if self.reader is not None:
            self.reader.cancel()
            try:await self.reader
            except asyncio.CancelledError:pass


def make_app(attempt,*,port=18680,bridge=None):
    bridge=bridge or TestBridge(attempt);cookie=secrets.token_urlsafe(32)
    origin=f'http://127.0.0.1:{port}'
    @asynccontextmanager
    async def lifespan(app):
        try:yield
        finally:await bridge.stop()
    app=FastAPI(lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
    @app.exception_handler(RequestValidationError)
    async def invalid_input(request,error):
        return JSONResponse({'detail':'Invalid setup input'},status_code=422)
    @app.middleware('http')
    async def local_only(request,call_next):
        if (request.headers.get('host')!=f'127.0.0.1:{port}'
                or request.client is None or request.client.host!='127.0.0.1'):
            return JSONResponse({'detail':'Localhost only'},status_code=403)
        if request.url.path.startswith('/api/'):
            if not secrets.compare_digest(request.cookies.get('binding_test',''),cookie):
                return JSONResponse({'detail':'Open the local test page first'},status_code=401)
            if request.method!='GET' and request.headers.get('origin')!=origin:
                return JSONResponse({'detail':'Same-origin request required'},status_code=403)
        response=await call_next(request)
        response.headers['Cache-Control']='no-store'
        response.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        return response
    @app.get('/')
    def page():
        response=FileResponse(ROOT/'web/interview-binding-test.html')
        response.set_cookie('binding_test',cookie,httponly=True,samesite='strict')
        return response
    @app.get('/interview-binding-test.js')
    def script():return FileResponse(ROOT/'web/js/interview-binding-test.js',media_type='text/javascript')
    @app.get('/interview-management.css')
    def style():return FileResponse(ROOT/'web/css/interview-management.css',media_type='text/css')
    @app.get('/api/status')
    async def status():return {**attempt.status(),'connection':bridge.connection}
    @app.post('/api/connect')
    async def connect(body:ConnectBody):
        try:await bridge.connect(body.secret.get_secret_value())
        except HTTPException:raise
        except Exception:
            bridge.connection='ERROR'
            raise HTTPException(503,'Unable to start SDK connection') from None
        return {'ok':True}
    @app.post('/api/disconnect')
    async def disconnect(body:EmptyBody):
        async with bridge.lock:
            await bridge.stop()
            bridge.process=None;bridge.reader=None;bridge.connection='DISCONNECTED'
        return {'ok':True}
    @app.post('/api/renew')
    async def renew(body:EmptyBody):
        async with bridge.lock:
            try:attempt.renew()
            except SessionError as error:raise HTTPException(409,str(error)) from None
        return {'ok':True}
    @app.post('/api/confirm')
    async def confirm(body:EmptyBody):
        async with bridge.lock:
            try:bound=await storage_call(attempt.confirm)
            except SessionError as error:raise HTTPException(409,str(error)) from None
        return {'ok':True,'session':bound}
    return app


if __name__=='__main__':
    import uvicorn
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--app-id',required=True)
    parser.add_argument('--port',type=int,default=18680)
    parser.add_argument('--data-dir',type=Path,required=True)
    args=parser.parse_args()
    directory=args.data_dir/('run-'+secrets.token_hex(6));directory.mkdir(parents=True,mode=0o700)
    db=directory/'interview.db';fd=os.open(db,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600);os.close(fd)
    attempt=LiveBindingAttempt(SessionStore(db),args.app_id)
    print(f'Local binding test: http://127.0.0.1:{args.port}/',flush=True)
    print(f'Test scene database: {db}',flush=True)
    uvicorn.run(make_app(attempt,port=args.port),host='127.0.0.1',port=args.port,log_level='warning',access_log=False)
