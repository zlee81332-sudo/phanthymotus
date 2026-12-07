"""Opt-in wiring only; no platform config/graph mutation or credential discovery."""
import json
import os
from pathlib import Path
import stat

from .core_sink import CoreEventSink
from .input_bridge import InputBridge, InputPolicy
from .interview_notifications import storage_call
from .ros_input import RosAsrSource, NativeRosAsrSource


def private_text(path, limit):
    path = Path(path)
    if not path.is_absolute():
        raise ValueError('private configuration path must be absolute')
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError('private configuration must be a regular 0600 file')
        stream = os.fdopen(fd, 'rb')
        fd = None
        with stream:
            data = stream.read(limit + 1)
            if len(data) > limit:
                raise ValueError('private configuration too large')
    finally:
        if fd is not None:
            os.close(fd)
    return data.decode('utf-8').strip()


class InputRuntime:
    def __init__(self, bridge, source):
        self.bridge = bridge
        self.source = source

    async def start(self):
        await self.bridge.start()
        try:
            await storage_call(self.source.start, self.bridge.offer)
        except BaseException:
            try:
                await storage_call(self.source.stop)
            finally:
                await self.bridge.stop()
            raise

    async def stop(self):
        try:
            await storage_call(self.source.stop)
        finally:
            await self.bridge.stop()

    def info(self):
        return {**self.bridge.info(), 'asr_subscription_active': self.source.active}


def from_file(path, gateway):
    settings = json.loads(private_text(path, 16384))
    if not isinstance(settings, dict) or type(settings.get('enabled', False)) is not bool:
        raise ValueError('invalid ASR configuration')
    if not settings.get('enabled', False):
        return None
    required = {'enabled', 'epoch', 'domain_id', 'publisher_name', 'publisher_namespace',
                'min_confidence', 'confidence_scale', 'core_url', 'core_token_file'}
    if set(settings) - (required | {'core_ca_file', 'native_receiver'}) or not required <= set(settings):
        raise ValueError('invalid ASR configuration fields')
    policy = InputPolicy(**{key: settings[key] for key in ('epoch', 'publisher_name', 'publisher_namespace', 'min_confidence', 'confidence_scale')})
    receiver = settings.get('native_receiver')
    source = (NativeRosAsrSource(gateway.scope.source_id, policy, settings['domain_id'], receiver)
              if receiver is not None else RosAsrSource(gateway.scope.source_id, policy, settings['domain_id']))
    token = private_text(settings['core_token_file'], 4096)
    ca_file = settings.get('core_ca_file')
    if ca_file is not None and (not isinstance(ca_file, str) or not Path(ca_file).is_absolute()):
        raise ValueError('Core CA path must be absolute')
    sink = CoreEventSink(settings['core_url'], token, ca_file=ca_file)
    return InputRuntime(InputBridge(gateway, policy, sink), source)
