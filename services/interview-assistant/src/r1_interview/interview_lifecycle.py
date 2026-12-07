"""Internal deadline reconciliation, independent of project-running/model/network.

Durable STARTED/EXPIRED facts are not playback acknowledgements. No transport or
robot action is registered here. Original UTC deadlines survive process restarts.
"""
import asyncio
import logging
import math

from .interview_management import check_runtime_database

logger = logging.getLogger(__name__)


class LifecycleWorker:
    def __init__(self, sessions, *, scan_interval_s=1, batch_size=256):
        if (type(scan_interval_s) not in (int, float) or not math.isfinite(scan_interval_s)
                or not 0.05 <= scan_interval_s <= 60):
            raise ValueError('invalid lifecycle scan interval')
        if type(batch_size) is not int or not 1 <= batch_size <= 4096:
            raise ValueError('invalid lifecycle batch size')
        self.sessions = sessions
        self.scan_interval_s = scan_interval_s
        self.batch_size = batch_size
        self._task = None
        self._closed = False
        self._lock = asyncio.Lock()
        self._lifecycle_lock = asyncio.Lock()
        self.last_success_at = None
        self.failures = 0

    async def reconcile(self):
        """Drain overdue batches without holding SQLite locks on the event loop."""
        async with self._lock:
            if self._closed:
                raise RuntimeError('interview lifecycle closed')
            expired = 0
            while True:
                # Cancelling to_thread does not stop SQLite. Shield and drain the
                # submitted transaction before acknowledging shutdown/cancellation.
                transaction = asyncio.create_task(asyncio.to_thread(
                    self.sessions.sweep_due, batch_size=self.batch_size))
                try:
                    result = await asyncio.shield(transaction)
                except asyncio.CancelledError:
                    try:
                        await transaction
                    except Exception:
                        pass
                    raise
                expired += result['expired']
                if not result['has_more']:
                    self.last_success_at = self.sessions.clock()
                    return expired
                await asyncio.sleep(0)

    async def start(self):
        async with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError('interview lifecycle closed')
            if self._task is not None:
                return
            # Catch up scenes that expired offline before Core accepts work.
            # Storage failure propagates rather than pretending recovery worked.
            await self.reconcile()

            async def run():
                while True:
                    await asyncio.sleep(self.scan_interval_s)
                    try:
                        await self.reconcile()
                    except Exception as error:
                        self.failures += 1
                        # No path, credentials, raw exception or interview data.
                        logger.warning('Interview deadline scan failed (%s); retrying', type(error).__name__)
            self._task = asyncio.create_task(run(), name='interview-lifecycle')

    async def stop(self):
        async with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
            if self._task is not None:
                self._task.cancel()
                try:
                    await self._task
                except asyncio.CancelledError:
                    pass
                self._task = None
            # Drain a manually requested reconciliation too, if any.
            async with self._lock:
                pass


def from_services(management, runtime, settings=None):
    """One worker for the shared DB, enabled iff an interview service is enabled."""
    if management is None and runtime is None:
        return None
    check_runtime_database(management, runtime)
    settings = {} if settings is None else settings
    if not isinstance(settings, dict) or set(settings) - {'scan_interval_s', 'batch_size'}:
        raise ValueError('invalid interview lifecycle configuration')
    sessions = (management if management is not None else runtime).sessions
    return LifecycleWorker(sessions, **settings)
