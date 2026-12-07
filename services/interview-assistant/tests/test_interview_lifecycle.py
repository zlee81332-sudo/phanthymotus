"""Automatic reconciliation and restart tests; fake UTC, real temporary SQLite."""
import asyncio
import concurrent.futures
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from r1_interview.interview_lifecycle import LifecycleWorker, from_services
from r1_interview.interview_notifications import InterviewContext, NotificationService
from r1_interview.interview_session import Examiner, SessionError, SessionStore


class Lifecycle(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / 'test.db'
        self.now = 1000.0
        self.sessions = SessionStore(self.path, clock=lambda:self.now)
        self.actor = Examiner('tenant','examiner','app')
        self.worker = LifecycleWorker(self.sessions, scan_interval_s=0.05, batch_size=2)
        self.addAsyncCleanup(self.worker.stop)

    def create(self, device='assistant', duration=60, *, start=True):
        sid=self.sessions.create_pending(device,'tenant','app')['session_id']
        self.sessions.bind_verified(sid,self.actor)
        self.sessions.configure(sid,self.actor,duration)
        if start: self.sessions.start(sid,self.actor)
        return sid

    def raw(self, sid):
        # Read without status(): tests must not accidentally trigger lazy expiry.
        with self.sessions._transaction() as db:
            return self.sessions._get(db,sid)

    def events(self, sid):
        with self.sessions._transaction() as db:
            return [dict(row) for row in db.execute('SELECT * FROM interview_events WHERE session_id=? ORDER BY version',(sid,))]

    async def until(self, predicate):
        async def wait():
            while not predicate(): await asyncio.sleep(0.01)
        await asyncio.wait_for(wait(),2)

    async def test_startup_expires_overdue_without_read_or_voice_input(self):
        sid=self.create(); self.now=1061
        await self.worker.start()
        self.assertEqual(self.raw(sid)['state'],'EXPIRED')
        self.assertEqual(self.raw(sid)['ended_at'],1060)
        self.assertEqual([e['event_type'] for e in self.events(sid)],['STARTED','EXPIRED'])

    async def test_background_expires_idle_scene_at_boundary(self):
        sid=self.create(); await self.worker.start()
        self.now=1060
        await self.until(lambda:self.raw(sid)['state']=='EXPIRED')
        self.assertEqual(self.events(sid)[-1]['created_at'],1060)

    async def test_restart_keeps_future_deadline_and_original_start_event(self):
        sid=self.create(); self.now=1020
        restarted=LifecycleWorker(SessionStore(self.path,clock=lambda:self.now))
        self.addAsyncCleanup(restarted.stop)
        await restarted.start()
        row=self.raw(sid)
        self.assertEqual((row['started_at'],row['deadline_at'],row['state']),(1000,1060,'RUNNING'))
        self.assertEqual(len(self.events(sid)),1)

    async def test_deadline_not_early_and_repeated_sweeps_are_idempotent(self):
        sid=self.create(); self.now=1059.999
        self.assertEqual(await self.worker.reconcile(),0)
        self.now=1060
        self.assertEqual(await self.worker.reconcile(),1)
        self.assertEqual(await self.worker.reconcile(),0)
        self.assertEqual(len(self.events(sid)),2)

    async def test_multi_batch_catch_up_leaves_future_and_ready_untouched(self):
        overdue=[self.create(f'old-{i}') for i in range(5)]
        future=self.create('future',duration=600)
        ready=self.create('ready',start=False)
        self.now=1100
        self.assertEqual(await self.worker.reconcile(),5)
        self.assertTrue(all(self.raw(s)['state']=='EXPIRED' for s in overdue))
        self.assertEqual(self.raw(future)['deadline_at'],1600)
        self.assertEqual(self.raw(ready)['state'],'READY')

    async def test_store_scan_transaction_is_bounded(self):
        for i in range(3): self.create(str(i))
        self.now=1100
        self.assertEqual(self.sessions.sweep_due(batch_size=2),{'expired':2,'has_more':True})
        self.assertEqual(self.sessions.sweep_due(batch_size=2),{'expired':1,'has_more':False})

    async def test_ended_scene_never_receives_expired_event(self):
        sid=self.create(); self.now=1020; self.sessions.end(sid,self.actor)
        self.now=1100; await self.worker.reconcile()
        self.assertEqual(self.raw(sid)['state'],'ENDED')
        self.assertEqual([e['event_type'] for e in self.events(sid)],['STARTED','ENDED'])

    async def test_expiry_cancels_queued_and_claimed_but_not_dispatched_requests(self):
        notifications=NotificationService(self.sessions)
        sid=self.create(); context=InterviewContext(sid,'assistant','tenant')
        help_id=notifications.submit(context,'HELP','one')['notification_id']
        notifications.claim()  # Claimed but not yet put onto any transport.
        review_id=notifications.submit(context,'REVIEW','two')['notification_id']
        self.now=1060; await self.worker.reconcile()
        for notification_id in [help_id,review_id]:
            self.assertEqual(notifications.status(context,notification_id)['state'],'CANCELLED')
        for kind in ['HELP','REVIEW']:
            with self.assertRaisesRegex(SessionError,'NOT_RUNNING'):
                notifications.submit(context,kind,'new-'+kind)

    async def test_scan_failure_rolls_back_state_event_and_message_cancellation(self):
        notifications=NotificationService(self.sessions)
        sid=self.create(); context=InterviewContext(sid,'assistant','tenant')
        notification_id=notifications.submit(context,'HELP','one')['notification_id']
        self.now=1060
        with patch.object(self.sessions,'_cancel_pending_notifications',side_effect=sqlite3.OperationalError('synthetic failure')):
            with self.assertRaises(sqlite3.OperationalError): await self.worker.reconcile()
        self.assertEqual(self.raw(sid)['state'],'RUNNING')
        self.assertEqual(len(self.events(sid)),1)
        with self.sessions._transaction() as db:
            self.assertEqual(db.execute('SELECT state FROM interview_notifications WHERE notification_id=?',(notification_id,)).fetchone()[0],'QUEUED')
        await self.worker.reconcile()
        self.assertEqual(self.raw(sid)['state'],'EXPIRED')

    async def test_failure_after_committed_batch_can_resume_without_duplicate_events(self):
        scenes=[self.create(str(i)) for i in range(5)]
        self.now=1100
        original=self.sessions.sweep_due
        calls=0
        def fail_second_batch(**kwargs):
            nonlocal calls
            calls+=1
            if calls==2: raise sqlite3.OperationalError('synthetic second batch failure')
            return original(**kwargs)
        with patch.object(self.sessions,'sweep_due',side_effect=fail_second_batch):
            with self.assertRaises(sqlite3.OperationalError): await self.worker.reconcile()
        self.assertEqual(sum(self.raw(s)['state']=='EXPIRED' for s in scenes),2)
        self.assertEqual(await self.worker.reconcile(),3)
        self.assertTrue(all(len(self.events(s))==2 for s in scenes))

    async def test_background_failure_retries_and_sanitizes_error_log(self):
        sid=self.create(); await self.worker.start(); original=self.sessions.sweep_due
        def fails_once(**kwargs):
            if not getattr(fails_once,'failed',False):
                fails_once.failed=True
                raise sqlite3.OperationalError('SYNTHETIC_PRIVATE_PATH')
            return original(**kwargs)
        self.now=1060
        with patch.object(self.sessions,'sweep_due',side_effect=fails_once), self.assertLogs('r1_interview.interview_lifecycle',level='WARNING') as logs:
            await self.until(lambda:self.raw(sid)['state']=='EXPIRED' and self.worker.last_success_at==1060)
        self.assertEqual(self.worker.failures,1)
        self.assertNotIn('SYNTHETIC_PRIVATE_PATH',' '.join(logs.output))
        self.assertEqual(self.worker.last_success_at,1060)

    async def test_startup_storage_failure_is_not_hidden(self):
        with patch.object(self.sessions,'sweep_due',side_effect=sqlite3.OperationalError('synthetic failure')):
            with self.assertRaises(sqlite3.OperationalError): await self.worker.start()
        self.assertIsNone(self.worker._task)
        await self.worker.start()
        self.assertIsNotNone(self.worker._task)

    async def test_repeated_and_concurrent_start_create_only_one_worker(self):
        await asyncio.gather(self.worker.start(),self.worker.start())
        task=self.worker._task
        await self.worker.start(); self.assertIs(task,self.worker._task)
        await self.worker.stop(); await self.worker.stop()
        self.assertTrue(task.done())
        with self.assertRaises(RuntimeError): await self.worker.start()

    async def test_shutdown_waits_for_submitted_sqlite_work(self):
        entered,release,finished=threading.Event(),threading.Event(),threading.Event()
        original=self.sessions.sweep_due
        def slow_scan(**kwargs):
            entered.set(); release.wait(2)
            try: return original(**kwargs)
            finally: finished.set()
        await self.worker.start()
        with patch.object(self.sessions,'sweep_due',side_effect=slow_scan):
            await self.until(entered.is_set)
            stop=asyncio.create_task(self.worker.stop())
            await asyncio.sleep(0.02)
            self.assertFalse(stop.done())
            release.set(); await asyncio.wait_for(stop,2)
        self.assertTrue(finished.is_set())

    async def test_scan_runs_off_event_loop(self):
        thread=threading.get_ident(); seen=[]; original=self.sessions.sweep_due
        def scan(**kwargs): seen.append(threading.get_ident()); return original(**kwargs)
        with patch.object(self.sessions,'sweep_due',side_effect=scan): await self.worker.reconcile()
        self.assertNotEqual(seen[0],thread)

    async def test_two_scanners_and_end_race_record_expired_once(self):
        sid=self.create(); self.now=1060
        def scan(): return self.sessions.sweep_due()
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            futures=[pool.submit(scan),pool.submit(scan),pool.submit(self.sessions.end,sid,self.actor)]
            for f in futures: f.result()
        self.assertEqual(self.raw(sid)['state'],'EXPIRED')
        self.assertEqual([e['event_type'] for e in self.events(sid)],['STARTED','EXPIRED'])

    async def test_new_scene_after_expiry_cannot_be_changed_by_old_deadline(self):
        old=self.create(); version=self.raw(old)['version']
        self.now=1060; await self.worker.reconcile()
        new=self.create()
        self.sessions.expire(old,version)
        await self.worker.reconcile()
        self.assertEqual(self.raw(new)['state'],'RUNNING')
        self.assertEqual(self.raw(new)['deadline_at'],1120)

    async def test_factory_uses_one_shared_database_and_respects_disabled_services(self):
        self.assertIsNone(from_services(None,None))
        service=types.SimpleNamespace(sessions=self.sessions)
        for management,runtime in [(service,None),(None,service),(service,service)]:
            worker=from_services(management,runtime)
            self.addAsyncCleanup(worker.stop)
            self.assertIs(worker.sessions,self.sessions)
        other=types.SimpleNamespace(sessions=SessionStore(self.path.with_name('other.db')))
        with self.assertRaisesRegex(ValueError,'share one database'): from_services(service,other)

    async def test_invalid_configuration_rejected(self):
        for value in [True,0,-1,float('nan'),float('inf'),'1',61]:
            with self.subTest(interval=value),self.assertRaises(ValueError): LifecycleWorker(self.sessions,scan_interval_s=value)
        for value in [True,0,4097,1.5,'1']:
            with self.subTest(batch=value),self.assertRaises(ValueError): self.sessions.sweep_due(batch_size=value)
            with self.assertRaises(ValueError): LifecycleWorker(self.sessions,batch_size=value)
        for value in [[],True,{'enabled':True}]:
            with self.assertRaises(ValueError): from_services(types.SimpleNamespace(sessions=self.sessions),None,value)
