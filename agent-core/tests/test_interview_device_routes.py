"""Management writes and candidate routes share durable state, no callbacks needed."""
import asyncio
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from interview_management import ManagementService, OperatorRegistry
from interview_notifications import NotificationService
from interview_runtime import CandidateRuntime, DeviceRoute, from_config
from interview_session import SessionStore
from interview_text import TextAssistant, ToolChoice
from test_interview_management import records, TOKENS


class DeviceRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'test.db'
        self.sessions = SessionStore(self.path)
        self.management = ManagementService(self.sessions, OperatorRegistry(records()))
        self.admin = self.management.registry.authenticate(TOKENS['admin'])
        self.examiner = self.management.registry.authenticate(TOKENS['examiner-a'])
        self.replies = []
        async def sink(reply): self.replies.append(reply['payload'])
        class Model:
            async def choose(model, *args): return ToolChoice('notify_examiner', {'kind':'HELP'})
        self.model = Model()
        self.runtime = CandidateRuntime(self.sessions, NotificationService(self.sessions), TextAssistant(self.model, 'test'), sink)
        self.addAsyncCleanup(self.runtime.stop)
        self.slot = DeviceRoute('/assistant/asr', 'assistant-a', self.admin.tenant_id, self.admin.app_id)
        self.runtime.install_device_route(self.slot)
        self.counter = 0

    def command(self, who, action, body=None, sid=None, key=None):
        self.counter += 1
        return self.management.command(who, action, body or {}, key or f'key-{self.counter}', sid)

    def create(self):
        return self.command(self.admin, 'CREATE', {'device_id':'assistant-a'})['session']['session_id']

    def running(self):
        sid=self.create()
        self.command(self.admin, 'BIND', {'examiner_id':self.examiner.principal_id}, sid)
        self.command(self.examiner, 'CONFIGURE', {'duration_s':3600}, sid)
        self.command(self.examiner, 'START', sid=sid)
        return sid

    async def test_empty_device_consumed_without_general_agent_fallback(self):
        self.assertTrue(await self.runtime.offer(self.slot.topic, 'help'))
        self.assertEqual(self.replies[-1]['code'], 'ROUTE_UNAVAILABLE')
        self.assertTrue(self.runtime._queue.empty())

    async def test_management_created_scene_is_automatically_selected(self):
        sid=self.running()
        await self.runtime.offer(self.slot.topic, 'help')
        await self.runtime.process_next()
        self.assertEqual(self.replies[-1]['session_id'], sid)
        self.assertEqual(self.replies[-1]['state'], 'QUEUED')

    async def test_queued_old_input_rejected_after_new_scene(self):
        old=self.running()
        await self.runtime.offer(self.slot.topic, 'help')
        self.command(self.examiner, 'END', sid=old)
        new=self.running()
        await self.runtime.process_next()
        self.assertEqual(self.replies[-1]['code'], 'ROUTE_CHANGED')
        await self.runtime.offer(self.slot.topic, 'new help')
        await self.runtime.process_next()
        self.assertEqual(self.replies[-1]['session_id'], new)
        with self.sessions._transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM interview_notifications WHERE session_id=?',(old,)).fetchone()[0],0)

    async def test_change_during_model_wait_cannot_notify_old_or_new_scene(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def choose(*args):
            started.set(); await release.wait()
            return ToolChoice('notify_examiner', {'kind':'HELP'})
        self.model.choose=choose
        old=self.running()
        await self.runtime.offer(self.slot.topic, 'help')
        task=asyncio.create_task(self.runtime.process_next())
        await started.wait()
        self.command(self.examiner,'END',sid=old)
        self.running()
        release.set(); await task
        self.assertEqual(self.replies[-1]['code'],'ROUTE_CHANGED')
        with self.sessions._transaction() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM interview_notifications').fetchone()[0],0)

    async def test_idempotent_start_does_not_invalidate_queued_input(self):
        sid=self.running()
        await self.runtime.offer(self.slot.topic,'help')
        self.command(self.examiner,'START',sid=sid,key=f'key-{self.counter}')
        await self.runtime.process_next()
        self.assertEqual(self.replies[-1]['state'],'QUEUED')

    async def test_restarted_runtime_resolves_existing_scene_from_database(self):
        sid=self.running()
        self.runtime.remove_route(self.slot.topic)
        replacement=CandidateRuntime(SessionStore(self.path),self.runtime.notifications,self.runtime.assistant,self.runtime.sink)
        self.addAsyncCleanup(replacement.stop)
        replacement.install_device_route(self.slot)
        await replacement.offer(self.slot.topic,'help'); await replacement.process_next()
        self.assertEqual(self.replies[-1]['session_id'],sid)

    async def test_reassigned_device_does_not_select_old_matching_realm(self):
        sid=self.running(); self.command(self.examiner,'END',sid=sid)
        self.sessions.create_pending('assistant-a','other-tenant','other-app')
        await self.runtime.offer(self.slot.topic,'help')
        self.assertEqual(self.replies[-1]['code'],'ROUTE_UNAVAILABLE')

    async def test_wrong_app_rejects_route_even_with_matching_tenant(self):
        self.running()
        self.runtime.install_device_route(DeviceRoute(self.slot.topic,self.slot.device_id,self.slot.tenant_id,'wrong-app'))
        await self.runtime.offer(self.slot.topic,'help')
        self.assertEqual(self.replies[-1]['code'],'ROUTE_UNAVAILABLE')

    async def test_removed_device_route_remains_reserved(self):
        self.running(); self.runtime.remove_route(self.slot.topic)
        await self.runtime.offer(self.slot.topic,'help')
        self.assertEqual(self.replies[-1]['code'],'ROUTE_UNAVAILABLE')

    async def test_factory_accepts_device_route_before_first_session(self):
        runtime=from_config({'enabled':True,'db_path':str(self.path),'routes':[vars(self.slot)]},
                            [{'slug':'r1_interview_assistant','active':True,'instruction':'test'}],
                            llm_call=None,sink=self.runtime.sink)
        self.addAsyncCleanup(runtime.stop)
        self.assertIn(self.slot.topic,runtime.topics)
        for field in ['app_id','tenant_id','device_id']:
            with self.assertRaises(ValueError):
                runtime.install_device_route(DeviceRoute(**{**vars(self.slot),field:''}))
