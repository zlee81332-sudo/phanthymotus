"""Explicit opt-in, protected files, DDS policy and subscription metadata checks."""
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from r1_interview.gateway import CandidateGateway
from r1_interview.input_bridge import InputPolicy
from r1_interview.input_runtime import from_file, private_text
from r1_interview.interview_session import SessionStore
from r1_interview.ros_input import RosAsrSource, NativeRosAsrSource, require_local_dds
from r1_interview.turns import Scope

PROFILE = '''<dds><profiles><transport_descriptors><transport_descriptor>
<transport_id>local</transport_id><type>UDPv4</type>
<interfaceWhiteList><address>127.0.0.1</address></interfaceWhiteList>
</transport_descriptor></transport_descriptors><participant is_default_profile="true"><rtps>
<userTransports><transport_id>local</transport_id></userTransports>
<useBuiltinTransports>false</useBuiltinTransports></rtps></participant></profiles></dds>'''


class InputConfigTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.profile = self.dir/'dds.xml'
        self.profile.write_text(PROFILE)

    def private(self,name,text):
        path = self.dir/name
        path.write_text(text)
        path.chmod(0o600)
        return path

    def test_requires_explicit_matching_loopback_fastdds_profile(self):
        env = {'RMW_IMPLEMENTATION':'rmw_fastrtps_cpp',
               'FASTRTPS_DEFAULT_PROFILES_FILE':str(self.profile),
               'FASTDDS_DEFAULT_PROFILES_FILE':str(self.profile)}
        with patch.dict(os.environ,env):
            require_local_dds()
            for text in [PROFILE.replace('127.0.0.1','0.0.0.0'), PROFILE.replace('false','true'),
                         PROFILE.replace('is_default_profile="true"','is_default_profile="false"'),
                         PROFILE.replace('UDPv4','SHM')]:
                self.profile.write_text(text)
                with self.assertRaises(ValueError):
                    require_local_dds()
            self.profile.write_text(PROFILE)
            with patch.dict(os.environ,{'RMW_IMPLEMENTATION':'rmw_cyclonedds_cpp'}):
                with self.assertRaises(ValueError):
                    require_local_dds()

    def test_private_file_refuses_public_symlink_nonregular_relative_or_oversized(self):
        path = self.private('secret','synthetic')
        self.assertEqual(private_text(path,32),'synthetic')
        path.chmod(0o644)
        with self.assertRaises(ValueError): private_text(path,32)
        path.chmod(0o600)
        alias = self.dir/'link'
        alias.symlink_to(path)
        with self.assertRaises(OSError): private_text(alias,32)
        with self.assertRaises(ValueError): private_text(path.name,32)
        with self.assertRaises(ValueError): private_text(path,3)
        with self.assertRaises(ValueError): private_text(self.dir,32)

    def test_disabled_input_needs_no_credentials_and_enabled_settings_are_strict(self):
        gateway = CandidateGateway(SessionStore(self.dir/'state.db'),Scope('b','tenant','cli_test','/r1/asr/text'))
        path = self.private('input.json',json.dumps({'enabled':False,'core_token_file':'not-read'}))
        self.assertIsNone(from_file(path,gateway))
        for settings in [{'enabled':'true'}, {'enabled':True}, {'enabled':True,'unknown':'x'}]:
            path.write_text(json.dumps(settings))
            with self.assertRaises(ValueError): from_file(path,gateway)
        token = self.private('token','synthetic-core-token-xxxxxxxx')
        settings = dict(enabled=True,epoch='a'*32,domain_id=42,publisher_name='r1_asr',publisher_namespace='/',
                        min_confidence=0.6,confidence_scale=1,core_url='https://localhost:15678/api/event',core_token_file=str(token))
        path.write_text(json.dumps(settings))
        runtime = from_file(path,gateway)
        self.assertFalse(runtime.source.active)
        self.assertIsNone(runtime.bridge._task)
        settings['core_url']='http://localhost:15678/api/event'
        path.write_text(json.dumps(settings))
        with self.assertRaises(ValueError): from_file(path,gateway)

    def test_callback_correlates_metadata_gid_with_unique_configured_publisher(self):
        source = RosAsrSource('/r1/asr/text',InputPolicy('a'*32),42)
        endpoint = types.SimpleNamespace(node_name='r1_asr',node_namespace='/',
                                        topic_type='std_msgs/msg/String',endpoint_gid=[1]*24)
        source._node = Mock()
        source._node.get_publishers_info_by_topic.return_value=[endpoint]
        source._callback=Mock()
        metadata = {'publisher_gid':[1]*24,'source_timestamp':1_000_000_000_000}
        source._receive(types.SimpleNamespace(data='synthetic'),metadata)
        source._callback.assert_called_once()
        self.assertEqual(source._callback.call_args.args[1].source_timestamp,1000)
        source._callback.reset_mock()
        for info in [{'source_timestamp':1000}, {'publisher_gid':[2]*24,'source_timestamp':1000},
                     {'publisher_gid':[1]*24,'source_timestamp':0}]:
            source._receive(types.SimpleNamespace(data='synthetic'),info)
        source._node.get_publishers_info_by_topic.return_value=[endpoint,endpoint]
        source._receive(types.SimpleNamespace(data='synthetic'),metadata)
        source._callback.assert_not_called()

    def test_native_private_pipe_frames_are_bounded_and_checked(self):
        source = NativeRosAsrSource('/r1/asr/text',InputPolicy('a'*32),42,sys.executable)
        source._callback=Mock()
        raw=json.dumps({'index':1,'text':'synthetic','confidence':0.9}).encode()
        frame=b'1000000000000\t'+b'ab'*16+b'\t'+raw.hex().encode()+b'\n'
        source._receive_line(frame)
        source._callback.assert_called_once()
        self.assertEqual(json.loads(source._callback.call_args.args[0])['index'],1)
        source._callback.reset_mock()
        for line in [b'no frame\n',frame[:-1],b'x'*20001,frame.replace(b'ab'*16,b'00'*16),
                     frame.replace(raw.hex().encode(),b'GG'),frame.replace(raw.hex().encode(),b'0')]:
            source._receive_line(line)
        source._callback.assert_not_called()
