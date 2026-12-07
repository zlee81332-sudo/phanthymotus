"""Guarded ASR receipt -> capability -> fixed Core event sink.

Metadata must come from the fixed ROS subscription, never message JSON. DDS node
names/GIDs are deployment checks, not cryptographic publisher authentication.
Raw speech and input capabilities stay in bounded memory and are not persisted.
"""
import asyncio
from dataclasses import dataclass
import hashlib
import json
import math
import re
import threading

from .interview_notifications import storage_call
from .interview_session import SessionError
from .turns import VerifiedInput


@dataclass(frozen=True)
class CaptureMetadata:
    topic: str
    publisher_gid: str
    publisher_name: str
    publisher_namespace: str
    publisher_count: int
    source_timestamp: float


@dataclass(frozen=True)
class InputPolicy:
    epoch: str
    publisher_name: str = 'r1_asr'
    publisher_namespace: str = '/'
    min_confidence: float = 0.6
    confidence_scale: int = 1

    def __post_init__(self):
        if (not isinstance(self.epoch, str) or not re.fullmatch(r'[a-f0-9]{32}', self.epoch)
                or not isinstance(self.publisher_name, str) or not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', self.publisher_name)
                or not isinstance(self.publisher_namespace, str) or not re.fullmatch(r'/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]*', self.publisher_namespace)
                or type(self.min_confidence) not in (int, float) or not math.isfinite(self.min_confidence)
                or not 0 <= self.min_confidence <= 1 or type(self.confidence_scale) is not int
                or self.confidence_scale not in (1, 100)):
            raise ValueError('invalid ASR input policy')


class CoreRejected(Exception):
    """Known application nonacceptance. No provider error content."""


class InputBridge:
    def __init__(self, gateway, policy, sink, *, max_pending=32):
        if not isinstance(policy, InputPolicy) or type(max_pending) is not int or not 1 <= max_pending <= 128:
            raise ValueError('invalid input bridge configuration')
        self.gateway = gateway
        self.sessions = gateway.sessions
        self.policy = policy
        self.sink = sink
        self._slots = threading.BoundedSemaphore(max_pending)
        self._closed = True
        self._loop = None
        self._queue = asyncio.Queue()
        self._task = None
        self.accepted = 0
        self.dropped = 0
        self.unknown = 0
        with self.sessions._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS interview_asr_receipts (
                source_id TEXT NOT NULL, epoch TEXT NOT NULL, sample_index INTEGER NOT NULL,
                publisher_digest TEXT NOT NULL,
                captured_at REAL NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('RESERVED','ACCEPTED','REJECTED','UNKNOWN')),
                PRIMARY KEY(source_id,epoch,sample_index)
            )''')
            # A prior crash may have sent the Core event. Never automatically replay it.
            db.execute("UPDATE interview_asr_receipts SET state='UNKNOWN' WHERE source_id=? AND epoch=? AND state='RESERVED'",
                       (gateway.scope.source_id, policy.epoch))

    def info(self):
        return {'asr_bridge_active': self._task is not None and not self._task.done() and not self._closed,
                'input_mode': 'guarded_local_dds', 'publisher_authentication': 'deployment_boundary_required',
                'trusted_ingress_connected': False}

    def _validate(self, raw, metadata):
        now = self.sessions.clock()
        p = self.policy
        if (not isinstance(raw, str) or len(raw.encode()) > 8192 or not isinstance(metadata, CaptureMetadata)
                or metadata.topic != self.gateway.scope.source_id or metadata.publisher_name != p.publisher_name
                or metadata.publisher_namespace != p.publisher_namespace or type(metadata.publisher_count) is not int
                or metadata.publisher_count != 1 or not isinstance(metadata.publisher_gid, str)
                or not re.fullmatch(r'(?:[a-f0-9]{32}|[a-f0-9]{48})', metadata.publisher_gid)
                or set(metadata.publisher_gid) == {'0'}
                or type(metadata.source_timestamp) not in (int, float) or not math.isfinite(metadata.source_timestamp)
                or not now - 30 <= metadata.source_timestamp <= now + 5):
            raise ValueError('invalid capture metadata')
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError('invalid ASR payload')
        index, text, confidence = data.get('index'), data.get('text'), data.get('confidence')
        if (type(index) is not int or not 0 <= index <= 2**53-1
                or not isinstance(text, str) or not 1 <= len(text.strip()) <= 2000
                or any(ord(c) < 32 for c in text)
                or type(confidence) not in (int, float) or not math.isfinite(confidence)
                or not p.min_confidence <= confidence / p.confidence_scale <= 1):
            raise ValueError('invalid ASR fields')
        # Extra JSON fields (identity/session/URL/time/token) cannot change scope.
        return index, text.strip()

    def _reserve(self, raw, metadata):
        index, text = self._validate(raw, metadata)
        source, epoch = self.gateway.scope.source_id, self.policy.epoch
        publisher = hashlib.sha256(metadata.publisher_gid.encode()).hexdigest()
        with self.sessions._transaction() as db:
            previous = db.execute('''SELECT publisher_digest,sample_index FROM interview_asr_receipts
                WHERE source_id=? AND epoch=? ORDER BY sample_index DESC LIMIT 1''', (source, epoch)).fetchone()
            if previous is not None and (previous['publisher_digest'] != publisher or index <= previous['sample_index']):
                return None
            db.execute("INSERT INTO interview_asr_receipts VALUES (?,?,?,?,?,'RESERVED')",
                       (source, epoch, index, publisher, metadata.source_timestamp))
        event = VerifiedInput(source, f'asr:{epoch}:{index}', metadata.source_timestamp)
        return index, text, event

    def _finish(self, index, state):
        with self.sessions._transaction() as db:
            db.execute('UPDATE interview_asr_receipts SET state=? WHERE source_id=? AND epoch=? AND sample_index=?',
                       (state, self.gateway.scope.source_id, self.policy.epoch, index))

    async def _deliver(self, raw, metadata):
        receipt = None
        reserved = {}
        def reserve():
            reserved["receipt"] = self._reserve(raw, metadata)
            return reserved["receipt"]
        try:
            receipt = await storage_call(reserve)
            if receipt is None:
                self.dropped += 1
                return
            index, text, event = receipt
            token = await storage_call(self.gateway.authority.issue, event)
            envelope = {'input_type': 'interview_asr', 'recognized_text': text, 'turn_token': token}
            payload = {'input_type': 'interview_asr', 'turn_token': token, 'input_id': event.event_id,
                       'captured_at': event.occurred_at}
            packet = {'source': 'interview:asr:' + self.gateway.scope.device_id,
                      'text': json.dumps(envelope, ensure_ascii=False), 'payload': payload}
            # Re-check just before network I/O after any DB/queue wait.
            await storage_call(self.gateway.authority.verify, token)
            if self.sessions.clock() - event.occurred_at > 30:
                raise SessionError('STALE_INPUT')
            await self.sink.send(packet)
            await storage_call(self._finish, index, 'ACCEPTED')
            self.accepted += 1
        except (ValueError, SessionError, CoreRejected):
            self.dropped += 1
            if receipt is not None:
                await storage_call(self._finish, receipt[0], 'REJECTED')
        except asyncio.CancelledError:
            receipt = receipt or reserved.get("receipt")
            if receipt is not None:
                await storage_call(self._finish, receipt[0], 'UNKNOWN')
            raise
        except Exception:
            self.unknown += 1
            if receipt is not None:
                await storage_call(self._finish, receipt[0], 'UNKNOWN')

    def offer(self, raw, metadata):
        """Only called by the subscription callback; thread-safe, bounded admission."""
        if (self._closed or self._loop is None or not isinstance(raw, str)
                or len(raw) > 8192 or not self._slots.acquire(blocking=False)):
            self.dropped += 1
            return False
        def enqueue():
            if self._closed:
                self._slots.release()
            else:
                self._queue.put_nowait((raw, metadata))
        try:
            self._loop.call_soon_threadsafe(enqueue)
            return True
        except RuntimeError:
            self._slots.release()
            self.dropped += 1
            return False

    async def start(self):
        if self._task is not None:
            raise RuntimeError('input bridge already started')
        self._loop = asyncio.get_running_loop()
        self._closed = False
        async def run():
            while not self._closed:
                raw, metadata = await self._queue.get()
                try:
                    await self._deliver(raw, metadata)
                except Exception:
                    self.unknown += 1
                finally:
                    self._slots.release()
                    self._queue.task_done()
        self._task = asyncio.create_task(run(), name='interview-asr-bridge')

    async def drain(self):
        # Barrier for callbacks admitted by offer() before this call.
        await asyncio.sleep(0)
        await self._queue.join()

    async def stop(self):
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
            self._slots.release()
