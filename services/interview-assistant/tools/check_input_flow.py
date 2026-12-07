"""Isolated real ROS -> native receiver -> bridge -> mock Core -> MCP query.

Requires compiled receiver, reviewed DDS profile, and ROS Python at /usr/bin/python3.
No live Core, robot, credentials or notification transport is used.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from r1_interview.core_sink import CoreEventSink
from r1_interview.gateway import CandidateGateway
from r1_interview.input_bridge import InputBridge, InputPolicy
from r1_interview.input_runtime import InputRuntime
from r1_interview.interview_session import Examiner, SessionStore
from r1_interview.ros_input import NativeRosAsrSource
from r1_interview.server import create_app
from r1_interview.turns import Scope

PUBLISH = '''import json,sys,time
import rclpy
from rclpy.context import Context
from rclpy.qos import QoSProfile,ReliabilityPolicy,DurabilityPolicy
from std_msgs.msg import String
context=Context()
rclpy.init(args=[],context=context,domain_id=212)
node=rclpy.create_node('r1_asr',namespace=sys.argv[1],context=context,enable_rosout=False)
qos=QoSProfile(depth=10,reliability=ReliabilityPolicy.BEST_EFFORT,durability=DurabilityPolicy.VOLATILE)
pub=node.create_publisher(String,sys.argv[2],qos)
msg=String();msg.data=json.dumps({'index':1,'text':'synthetic time query','confidence':0.9})
try:
    for _ in range(60):
        pub.publish(msg);time.sleep(0.08)
finally:
    node.destroy_node();context.try_shutdown()
'''


async def run(binary, profile):
    os.environ.update(RMW_IMPLEMENTATION='rmw_fastrtps_cpp',
                      FASTRTPS_DEFAULT_PROFILES_FILE=str(profile),FASTDDS_DEFAULT_PROFILES_FILE=str(profile))
    namespace='/interview_e2e_'+uuid.uuid4().hex[:10]
    topic=namespace+'/asr'
    packets=[]
    received=asyncio.Event()
    async def core(request):
        assert request.headers['Authorization']=='Bearer synthetic-core-token-xxxxxxxx'
        packets.append(await request.json())
        received.set()
        return web.json_response({'code':200})
    app=web.Application()
    app.router.add_post('/api/event',core)
    core_client=TestClient(TestServer(app))
    await core_client.start_server()
    client=None;publisher=None
    try:
        with tempfile.TemporaryDirectory() as directory:
            sessions=SessionStore(Path(directory)/'state.db')
            examiner=Examiner('fixture-tenant','ou_fixture','cli_fixture')
            sid=sessions.create_pending('assistant-b','fixture-tenant','cli_fixture')['session_id']
            sessions.bind_verified(sid,examiner);sessions.configure(sid,examiner,300);sessions.start(sid,examiner)
            gateway=CandidateGateway(sessions,Scope('assistant-b','fixture-tenant','cli_fixture',topic))
            policy=InputPolicy(uuid.uuid4().hex,publisher_namespace=namespace)
            sink=CoreEventSink(str(core_client.make_url('/api/event')),'synthetic-core-token-xxxxxxxx',test_http=True)
            source=NativeRosAsrSource(topic,policy,212,str(binary))
            bridge=InputBridge(gateway,policy,sink)
            runtime=InputRuntime(bridge,source)
            client=TestClient(TestServer(create_app(gateway,input_runtime=runtime)))
            await client.start_server()
            env=dict(os.environ,ROS_DOMAIN_ID='212')
            publisher=subprocess.Popen(['/usr/bin/python3','-c',PUBLISH,namespace,topic],env=env,
                                       stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            await asyncio.wait_for(received.wait(),8)
            body=json.loads(packets[0]['text'])
            response=await client.post('/mcp',json={'jsonrpc':'2.0','id':1,'method':'tools/call',
                'params':{'name':'interview_session','arguments':{'action':'status','turn_token':body['turn_token']}}})
            result=await response.json()
            value=json.loads(result['result']['content'][0]['text'])
            assert value['ok'] and value['state']=='RUNNING' and 0<value['remaining_s']<=300
            await asyncio.to_thread(publisher.wait,8)
            await bridge.drain()
            assert len(packets)==1, 'duplicate ASR index caused repeated Core event'
            assert source.active
            await client.close()
            client=None
            print('PASS: real isolated ROS -> native metadata receiver -> signed input -> mock Core HTTP -> MCP time query; duplicate index delivered once; no hardware/live Core/notification sends.')
    finally:
        if publisher is not None and publisher.poll() is None:
            publisher.terminate()
            await asyncio.to_thread(publisher.wait,5)
        if client is not None:
            await client.close()
        await core_client.close()


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('native_receiver',type=Path)
    parser.add_argument('dds_profile',type=Path)
    args=parser.parse_args()
    asyncio.run(run(args.native_receiver.resolve(),args.dds_profile.resolve()))
