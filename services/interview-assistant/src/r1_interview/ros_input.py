"""Optional fixed ROS2 subscription, loaded only on explicitly configured startup.

Loopback DDS and publisher metadata checks do not replace OS isolation or DDS
security. The model must not be able to publish on this protected input bus.
"""
import os
import re
from pathlib import Path
import threading
import xml.etree.ElementTree as ET

from .input_bridge import CaptureMetadata


def require_local_dds():
    if os.environ.get('RMW_IMPLEMENTATION') != 'rmw_fastrtps_cpp':
        raise ValueError('ASR requires the reviewed local FastDDS configuration')
    path = os.environ.get('FASTDDS_DEFAULT_PROFILES_FILE') or os.environ.get('FASTRTPS_DEFAULT_PROFILES_FILE')
    if not path:
        raise ValueError('ASR requires an explicit DDS profile')
    raw = Path(path).read_bytes()
    if len(raw) > 16384:
        raise ValueError('DDS profile too large')
    root = ET.fromstring(raw)
    def nodes(name):
        return [node for node in root.iter() if node.tag.split('}')[-1] == name]
    def texts(name):
        return [(node.text or '').strip() for node in nodes(name)]
    participants = nodes('participant')
    descriptors = nodes('transport_descriptor')
    if (len(participants) != 1 or participants[0].get('is_default_profile') != 'true'
            or len(descriptors) != 1 or texts('type') != ['UDPv4']
            or texts('useBuiltinTransports') != ['false'] or texts('address') != ['127.0.0.1']
            or len(nodes('interfaceWhiteList')) != 1
            or len(texts('transport_id')) != 2 or len(set(texts('transport_id'))) != 1):
        raise ValueError('DDS profile is not the reviewed loopback-only shape')


def gid_hex(value):
    try:
        data = bytes(value)
    except (TypeError, ValueError):
        return ''
    return data.hex() if len(data) in (16, 24) and any(data) else ''


class RosAsrSource:
    def __init__(self, topic, policy, domain_id):
        if (not isinstance(topic, str) or not topic.startswith('/') or type(domain_id) is not int
                or not 0 <= domain_id <= 232):
            raise ValueError('invalid fixed ROS source')
        self.topic = topic
        self.policy = policy
        self.domain_id = domain_id
        self._context = self._node = self._executor = self._thread = None
        self._callback = None
        self.rejected = 0

    @property
    def active(self):
        thread = self._thread
        return thread is not None and thread.is_alive()

    def _receive(self, msg, info):
        try:
            endpoints = self._node.get_publishers_info_by_topic(self.topic)
            if len(endpoints) != 1:
                self.rejected += 1
                return
            endpoint = endpoints[0]
            field = info.get if isinstance(info, dict) else lambda name: getattr(info, name, None)
            gid = gid_hex(field('publisher_gid'))
            timestamp = field('source_timestamp')
            if (not gid or gid != gid_hex(endpoint.endpoint_gid)
                    or endpoint.node_name != self.policy.publisher_name
                    or endpoint.node_namespace != self.policy.publisher_namespace
                    or endpoint.topic_type != 'std_msgs/msg/String'
                    or type(timestamp) is not int or timestamp <= 0):
                self.rejected += 1
                return
            self._callback(msg.data, CaptureMetadata(self.topic, gid, endpoint.node_name,
                endpoint.node_namespace, len(endpoints), timestamp / 1_000_000_000))
        except Exception:
            self.rejected += 1  # no raw speech, tokens or metadata in logs

    def start(self, callback):
        if self._context is not None:
            raise RuntimeError('ROS input already initialized')
        require_local_dds()
        # ROS needs the Python ABI shipped with the target ROS distro.
        import rclpy
        from rclpy.context import Context
        from rclpy.executors import SingleThreadedExecutor
        from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy
        from std_msgs.msg import String
        self._callback = callback
        self._context = Context()
        try:
            rclpy.init(args=[], context=self._context, domain_id=self.domain_id)
            self._node = rclpy.create_node('interview_asr_input', context=self._context,
                                          use_global_arguments=False, enable_rosout=False)
            qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.BEST_EFFORT,
                             durability=DurabilityPolicy.VOLATILE)
            self._node.create_subscription(String, self.topic, self._receive, qos)
            self._executor = SingleThreadedExecutor(context=self._context)
            self._executor.add_node(self._node)
            self._thread = threading.Thread(target=self._executor.spin, daemon=True, name='interview-ros-input')
            self._thread.start()
        except BaseException:
            self.stop()
            raise

    def stop(self):
        if self._executor is not None:
            if not self._executor.shutdown(timeout_sec=5):
                raise RuntimeError('ROS input did not stop')
        if self._thread is not None:
            self._thread.join(timeout=5)
            if self._thread.is_alive():
                raise RuntimeError('ROS input thread did not stop')
        if self._node is not None:
            self._node.destroy_node()
        if self._context is not None:
            self._context.try_shutdown()
        self._context = self._node = self._executor = self._thread = None
        self._callback = None


class NativeRosAsrSource:
    """Jazzy receiver process: full RMW metadata over a private inherited pipe."""
    def __init__(self, topic, policy, domain_id, executable):
        RosAsrSource(topic, policy, domain_id)  # same fixed-source validation
        path = Path(executable)
        if not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError('native ROS receiver must be an existing absolute executable')
        self.topic, self.policy, self.domain_id = topic, policy, domain_id
        self.executable = str(path)
        self._process = self._thread = None
        self._callback = None
        self.rejected = 0

    @property
    def active(self):
        process = self._process
        thread = self._thread
        return process is not None and process.poll() is None and thread is not None and thread.is_alive()

    def _receive_line(self, line):
        try:
            if not isinstance(line, bytes) or len(line) > 20000 or not line.endswith(b'\n'):
                raise ValueError('invalid receiver frame')
            fields = line.strip().split(b'\t')
            if len(fields) != 3 or not fields[0].isdigit() or len(fields[0]) > 20:
                raise ValueError('invalid receiver metadata')
            timestamp = int(fields[0]) / 1_000_000_000
            gid = fields[1].decode('ascii')
            if len(gid) not in (32,48) or any(c not in '0123456789abcdef' for c in gid) or set(gid)=={'0'}:
                raise ValueError('invalid receiver GID')
            # Parent receives data only from its own reviewed executable, not a socket.
            if len(fields[2]) > 16384 or not re.fullmatch(b'[0-9a-f]+', fields[2]) or len(fields[2]) % 2:
                raise ValueError('receiver payload too large')
            raw = bytes.fromhex(fields[2].decode('ascii')).decode('utf-8')
            self._callback(raw, CaptureMetadata(self.topic, gid, self.policy.publisher_name,
                self.policy.publisher_namespace, 1, timestamp))
        except Exception:
            self.rejected += 1

    def start(self, callback):
        if self._process is not None:
            raise RuntimeError('native receiver already started')
        require_local_dds()
        import subprocess
        # Only ROS runtime variables cross into the receiver; no Core token/config.
        keep = ('PATH','LD_LIBRARY_PATH','AMENT_PREFIX_PATH','RMW_IMPLEMENTATION',
                'FASTRTPS_DEFAULT_PROFILES_FILE','FASTDDS_DEFAULT_PROFILES_FILE','HOME')
        env = {key: os.environ[key] for key in keep if key in os.environ}
        env.update(ROS_DOMAIN_ID=str(self.domain_id), RCUTILS_LOGGING_USE_STDOUT='0')
        self._callback = callback
        self._process = subprocess.Popen([self.executable,self.topic,self.policy.publisher_name,self.policy.publisher_namespace],
                                         stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,env=env)
        process = self._process
        def read():
            while True:
                line = process.stdout.readline(20001)
                if not line:
                    break
                self._receive_line(line)
        self._thread = threading.Thread(target=read,daemon=True,name='interview-native-input')
        self._thread.start()

    def stop(self):
        import subprocess
        process = self._process
        if process is not None:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
            if self._thread is not None:
                self._thread.join(timeout=5)
                if self._thread.is_alive():
                    raise RuntimeError('receiver pipe did not stop')
            process.stdout.close()
        self._process = self._thread = None
        self._callback = None
