"""Synthetic clock/restart walkthrough; no network, live config, audio or robot."""
import asyncio
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from interview_lifecycle import LifecycleWorker
from interview_notifications import InterviewContext, NotificationService
from interview_session import Examiner, SessionError, SessionStore


async def main():
    print('离线演示：临时 SQLite、合成身份和可推进时钟；不读取生产配置或发送消息。')
    now = [1000.0]
    with tempfile.TemporaryDirectory(prefix='interview-lifecycle-') as directory:
        path = Path(directory) / 'demo.db'
        sessions = SessionStore(path, clock=lambda:now[0])
        actor = Examiner('demo-tenant','demo-examiner','demo-app')
        sid = sessions.create_pending('demo-assistant','demo-tenant','demo-app')['session_id']
        sessions.bind_verified(sid,actor)
        sessions.configure(sid,actor,60)
        sessions.start(sid,actor)
        notifications = NotificationService(sessions)
        context = InterviewContext(sid,'demo-assistant','demo-tenant')
        notification = notifications.submit(context,'HELP','demo-help')
        worker = LifecycleWorker(sessions)
        try:
            await worker.start()
            print('1. 面试开始，原截止时间为 1060；已记录一条待发送求助。')
        finally:
            await worker.stop()
        now[0] = 1020
        restarted = SessionStore(path,clock=lambda:now[0])
        worker = LifecycleWorker(restarted)
        try:
            await worker.start()
            state = restarted.status(sid)
            assert state['deadline_at']==1060 and state['remaining_s']==40
            print('2. 第一次重启：剩余 40 秒，截止时间仍为 1060，没有重新计时。')
        finally:
            await worker.stop()
        now[0] = 1100
        worker = LifecycleWorker(SessionStore(path,clock=lambda:now[0]))
        try:
            await worker.start()
            # Inspect directly: recovery must work without a status query.
            with sessions._transaction() as db:
                state = sessions._get(db,sid)
                events = db.execute('SELECT event_type FROM interview_events WHERE session_id=? ORDER BY version',(sid,)).fetchall()
            assert state['state']=='EXPIRED' and state['ended_at']==1060
            assert [event['event_type'] for event in events]==['STARTED','EXPIRED']
            print('3. 第二次重启时已超时：自动到期，结束时间记为原截止时间 1060。')
            assert notifications.status(context,notification['notification_id'])['state']=='CANCELLED'
            print('4. 停机前尚未发送的求助已取消。')
            for kind in ['HELP','REVIEW']:
                try:
                    notifications.submit(context,kind,'demo-after-'+kind)
                    raise AssertionError('late request accepted')
                except SessionError as error:
                    assert str(error)=='NOT_RUNNING'
            print('5. 到期后的新求助和验收申请均被拒绝。')
            await worker.reconcile()
            with sessions._transaction() as db:
                assert db.execute('SELECT count(*) FROM interview_events WHERE session_id=?',(sid,)).fetchone()[0]==2
            print('6. 重复扫描没有重复生成开始/到期事件；这些事件尚未投递为语音播报。')
        finally:
            await worker.stop()


if __name__=='__main__':
    asyncio.run(main())
