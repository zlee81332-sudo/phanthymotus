"""Private subprocess: credentials arrive on stdin, accepted SDK events on stdout.

Not a public JSON verifier. Parent must launch this process itself and own pipes.
"""
import asyncio
import json
import logging
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'src'))
from interview_live_binding import sdk_message


def main():
    config=json.loads(sys.stdin.readline())
    app_id=config['app_id']; secret=config.pop('secret')
    allow_external=config.get('allow_external') is True
    logging.disable(logging.CRITICAL)
    loop=asyncio.new_event_loop();asyncio.set_event_loop(loop)
    import lark_oapi as lark
    import lark_oapi.ws.client as ws
    # Existing project SDK proxy policy, without importing the Channel package.
    hook=getattr(ws,'_ws_connect_kwargs',None)
    if hook is not None:
        ws._ws_connect_kwargs=lambda *a,**kw:{k:v for k,v in hook(*a,**kw).items() if k!='proxy'}
    post=ws.requests.post
    def bounded_post(url,*args,**kwargs):
        if url!='https://open.feishu.cn'+ws.GEN_ENDPOINT_URI:
            raise ValueError('unexpected SDK endpoint')
        kwargs['timeout']=(5,15);kwargs['allow_redirects']=False
        return post(url,*args,**kwargs)
    ws.requests.post=bounded_post
    def emit(value):print(json.dumps(value,ensure_ascii=False),flush=True)
    def callback(data):
        try:emit({'type':'identity','value':sdk_message(data,app_id,allow_external=allow_external)})
        except Exception:pass  # Irrelevant messages never leave the SDK child.
    handler=lark.EventDispatcherHandler.builder('','').register_p2_im_message_receive_v1(callback).build()
    client=lark.ws.Client(app_id=app_id,app_secret=secret,event_handler=handler,log_level=lark.LogLevel.ERROR)
    # Public start blocks forever. Observe the SDK's successful connection boundary
    # so the local UI never labels a merely created process as connected.
    connect=client._connect
    async def connected():
        await connect()
        emit({'type':'connected'})
    client._connect=connected
    disconnect=client._disconnect
    async def disconnected():
        try:await disconnect()
        finally:emit({'type':'reconnecting'})
    client._disconnect=disconnected
    client.start()


if __name__=='__main__':
    try:main()
    except BaseException:
        print(json.dumps({'type':'error','code':'SDK_CONNECTION_FAILED'}),flush=True)
        sys.exit(1)
