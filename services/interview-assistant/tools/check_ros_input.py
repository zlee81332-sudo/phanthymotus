"""Opt-in isolated ROS2 test: synthetic String, domain 212, no Core or hardware.

Run under the Python ABI of the locally installed ROS distro. Requires the
reviewed loopback-only FastDDS profile path as its sole argument.
"""
import json
import os
from pathlib import Path
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
profile = Path(sys.argv[1]).resolve()
os.environ['RMW_IMPLEMENTATION'] = 'rmw_fastrtps_cpp'
os.environ['FASTRTPS_DEFAULT_PROFILES_FILE'] = str(profile)
os.environ['FASTDDS_DEFAULT_PROFILES_FILE'] = str(profile)
from r1_interview.input_bridge import InputPolicy
from r1_interview.ros_input import RosAsrSource, NativeRosAsrSource
import rclpy
from rclpy.context import Context
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy
from std_msgs.msg import String

namespace = '/interview_test_' + uuid.uuid4().hex[:10]
topic = namespace + '/asr'
policy = InputPolicy('a'*32, publisher_namespace=namespace)
source = (NativeRosAsrSource(topic,policy,212,sys.argv[2]) if len(sys.argv)>2
          else RosAsrSource(topic, policy, 212))
received = []
ready = threading.Event()
def record(raw, metadata):
    received.append((raw, metadata))
    ready.set()
context = Context()
node = None
try:
    source.start(record)
    rclpy.init(args=[], context=context, domain_id=212)
    node = rclpy.create_node('r1_asr', namespace=namespace, context=context, enable_rosout=False)
    qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.BEST_EFFORT, durability=DurabilityPolicy.VOLATILE)
    publisher = node.create_publisher(String, topic, qos)
    message = String()
    message.data = json.dumps({'index': 1, 'text': 'synthetic offline test', 'confidence': 0.9})
    deadline = time.monotonic() + 8
    while not ready.is_set() and time.monotonic() < deadline:
        publisher.publish(message)
        ready.wait(0.1)
    assert received, 'no receipt with publisher/timestamp metadata'
    raw, metadata = received[0]
    assert metadata.topic == topic and metadata.publisher_count == 1
    assert metadata.publisher_name == 'r1_asr' and metadata.publisher_namespace == namespace
    assert len(metadata.publisher_gid) in (32,48) and abs(time.time() - metadata.source_timestamp) < 5
    assert json.loads(raw)['index'] == 1
    # A second writer on the same topic must not be accepted, even with the same node name.
    second = node.create_publisher(String, topic, qos)
    message.data = json.dumps({'index':2,'text':'second publisher must be rejected','confidence':0.9})
    for _ in range(12):
        second.publish(message)
        threading.Event().wait(0.05)
    assert not any(json.loads(raw)['index']==2 for raw,_ in received), 'second writer was accepted'
    node.destroy_publisher(second)
    print('PASS: actual ROS2 callback with publisher GID and source timestamp; isolated domain 212 and random topic; no Core/hardware/messages.')
finally:
    source.stop()
    if node is not None:
        node.destroy_node()
    context.try_shutdown()
