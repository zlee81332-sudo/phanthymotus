"""Persistent internal HELP/REVIEW outbox. Optional transport, no Agent registration.

Runtime context must come from a trusted adapter. Recipient and text are resolved
by this service, never supplied by the candidate. Sending runs outside the DB
transaction, after a committed dispatch marker. Ambiguous outcomes are never
automatically retried. A real adapter must enforce an I/O timeout.
"""

import asyncio
import datetime
import math
import uuid
from dataclasses import dataclass
from typing import Protocol

from .interview_session import SessionError, SessionStore


@dataclass(frozen=True)
class InterviewContext:
    session_id: str
    device_id: str
    tenant_id: str


@dataclass(frozen=True)
class Claim:
    notification_id: str
    lease_token: str


@dataclass(frozen=True)
class Delivery:
    notification_id: str
    tenant_id: str
    app_id: str
    examiner_ref: str
    text: str


@dataclass(frozen=True)
class Accepted:
    message_id: str


class NotAccepted(Exception):
    """Proven nonacceptance: provider rejection or local refusal before message POST."""

    def __init__(self, *, retryable: bool = False, retry_after_s=None):
        super().__init__('NOT_ACCEPTED')
        self.retryable = retryable
        self.retry_after_s = retry_after_s


class NotificationAdapter(Protocol):
    async def send(self, delivery: Delivery) -> Accepted:
        ...


async def storage_call(function, *args, **kwargs):
    """Do SQLite work off-loop; drain the submitted transaction on cancellation."""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        except Exception:
            pass
        raise


class NotificationService:
    def __init__(self, sessions: SessionStore, *, cooldown_s: float = 30,
                 lease_s: float = 30, retry_base_s: float = 5, max_attempts: int = 3):
        for value in (cooldown_s, lease_s, retry_base_s):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError('invalid notification timing')
        if type(max_attempts) is not int or not 1 <= max_attempts <= 10:
            raise ValueError('invalid notification attempts')
        self.sessions = sessions
        self.cooldown_s = cooldown_s
        self.lease_s = lease_s
        self.retry_base_s = retry_base_s
        self.max_attempts = max_attempts
        with sessions._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS interview_notifications (
                notification_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('HELP','REVIEW')),
                state TEXT NOT NULL CHECK(state IN
                    ('QUEUED','SENDING','SENT','FAILED','UNKNOWN','CANCELLED')),
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt_at REAL NOT NULL,
                lease_token TEXT,
                lease_until REAL,
                dispatch_started_at REAL,
                message_id TEXT
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS interview_notification_requests (
                session_id TEXT NOT NULL, kind TEXT NOT NULL, request_id TEXT NOT NULL,
                notification_id TEXT NOT NULL,
                PRIMARY KEY(session_id,kind,request_id)
            )''')
            db.execute('''CREATE INDEX IF NOT EXISTS interview_notification_due
                       ON interview_notifications(state,next_attempt_at)''')
            db.execute('''CREATE INDEX IF NOT EXISTS interview_notification_cooldown
                       ON interview_notifications(session_id,kind,created_at)''')

    def _scoped(self, db, context):
        if not isinstance(context, InterviewContext):
            raise SessionError('INVALID_CONTEXT')
        row = self.sessions._get(db, context.session_id)
        if row['device_id'] != context.device_id or row['tenant_id'] != context.tenant_id:
            raise SessionError('FORBIDDEN')
        return row

    @staticmethod
    def _public(row):
        # Internal recipient identifiers and provider failures never reach the candidate.
        return {'notification_id': row['notification_id'], 'kind': row['kind'], 'state': row['state']}

    @staticmethod
    def feedback(result):
        return {
            'QUEUED': '已记录，正在联系考官。',
            'SENDING': '已记录，正在联系考官。',
            'SENT': '通知已发送。',
            'FAILED': '暂时联系不上考官，请联系现场工作人员。',
            'UNKNOWN': '发送结果尚未确认，请联系现场工作人员。',
            'CANCELLED': '场次已结束，本次通知已取消。',
        }[result['state']]

    def submit(self, context: InterviewContext, kind: str, request_id: str) -> dict:
        if kind not in ('HELP', 'REVIEW'):
            raise SessionError('INVALID_NOTIFICATION_TYPE')
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128:
            raise SessionError('INVALID_REQUEST_ID')
        error = None
        result = None
        with self.sessions._transaction() as db:
            now = self.sessions.clock()
            session = self.sessions._expire(db, self._scoped(db, context), now)
            existing = db.execute('''SELECT n.* FROM interview_notification_requests r
                JOIN interview_notifications n USING(notification_id)
                WHERE r.session_id=? AND r.kind=? AND r.request_id=?''',
                                  (context.session_id, kind, request_id)).fetchone()
            if existing is not None:
                result = self._public(existing)
            elif session['state'] != 'RUNNING':
                error = 'NOT_RUNNING'
            elif not session['examiner_ref'] or not session['examiner_app_id']:
                error = 'NO_BINDING'
            else:
                recent = db.execute('''SELECT * FROM interview_notifications
                    WHERE session_id=? AND kind=? AND created_at>?
                    ORDER BY created_at DESC LIMIT 1''',
                                    (context.session_id, kind, now - self.cooldown_s)).fetchone()
                if recent is None:
                    notification_id = uuid.uuid4().hex
                    db.execute('''INSERT INTO interview_notifications
                        (notification_id,session_id,kind,state,created_at,updated_at,next_attempt_at)
                        VALUES (?,?,?,'QUEUED',?,?,?)''',
                               (notification_id, context.session_id, kind, now, now, now))
                    recent = db.execute('SELECT * FROM interview_notifications WHERE notification_id=?',
                                        (notification_id,)).fetchone()
                db.execute('INSERT INTO interview_notification_requests VALUES (?,?,?,?)',
                           (context.session_id, kind, request_id, recent['notification_id']))
                result = self._public(recent)
        # Preserve any expiration transition even when a new request is refused.
        if error:
            raise SessionError(error)
        return result

    def status(self, context: InterviewContext, notification_id: str) -> dict:
        with self.sessions._transaction() as db:
            self.sessions._expire(db, self._scoped(db, context), self.sessions.clock())
            row = db.execute('''SELECT * FROM interview_notifications
                WHERE notification_id=? AND session_id=?''',
                             (notification_id, context.session_id)).fetchone()
            if row is None:
                raise SessionError('NO_NOTIFICATION')
            return self._public(row)

    def claim(self) -> Claim | None:
        """Lease one pending notification; expired in-flight sends become UNKNOWN."""
        with self.sessions._transaction() as db:
            now = self.sessions.clock()
            db.execute('''UPDATE interview_notifications SET state='UNKNOWN', updated_at=?
                WHERE state='SENDING' AND lease_until<=? AND dispatch_started_at IS NOT NULL''',
                       (now, now))
            db.execute('''UPDATE interview_notifications SET state='QUEUED', updated_at=?,
                lease_token=NULL,lease_until=NULL
                WHERE state='SENDING' AND lease_until<=? AND dispatch_started_at IS NULL''', (now, now))
            rows = db.execute('''SELECT * FROM interview_notifications
                WHERE state='QUEUED' AND next_attempt_at<=? ORDER BY created_at,notification_id LIMIT 100''',
                              (now,)).fetchall()
            for row in rows:
                session = self.sessions._expire(db, self.sessions._get(db, row['session_id']), now)
                if session['state'] != 'RUNNING':
                    self.sessions._cancel_pending_notifications(db, row['session_id'], now)
                    continue
                token = uuid.uuid4().hex
                db.execute('''UPDATE interview_notifications SET state='SENDING',updated_at=?,
                    lease_token=?,lease_until=?,dispatch_started_at=NULL WHERE notification_id=?''',
                           (now, token, now + self.lease_s, row['notification_id']))
                return Claim(row['notification_id'], token)
        return None

    def _prepare(self, claim):
        with self.sessions._transaction() as db:
            now = self.sessions.clock()
            row = db.execute('SELECT * FROM interview_notifications WHERE notification_id=?',
                             (claim.notification_id,)).fetchone()
            if (row is None or row['state'] != 'SENDING' or row['lease_token'] != claim.lease_token
                    or row['lease_until'] <= now or row['dispatch_started_at'] is not None):
                return None
            session = self.sessions._expire(db, self.sessions._get(db, row['session_id']), now)
            if session['state'] != 'RUNNING':
                self.sessions._cancel_pending_notifications(db, row['session_id'], now)
                return None
            db.execute('''UPDATE interview_notifications SET dispatch_started_at=?,attempts=attempts+1,
                       updated_at=? WHERE notification_id=?''', (now, now, claim.notification_id))
            requested_at = datetime.datetime.fromtimestamp(row['created_at'], datetime.timezone.utc).isoformat()
            label = {'HELP': '考生请求帮助', 'REVIEW': '考生申请验收'}[row['kind']]
            text = (f"{label}\n考场设备：{session['device_id']}\n"
                    f"场次：{session['session_id'][:8]}\n请求时间：{requested_at}\n"
                    f"剩余时间：{max(0, math.ceil(session['deadline_at'] - now))} 秒")
            return Delivery(row['notification_id'], session['tenant_id'], session['examiner_app_id'],
                            session['examiner_ref'], text)

    def _finish(self, claim, state, *, message_id=None, retryable=False, retry_after_s=None):
        with self.sessions._transaction() as db:
            now = self.sessions.clock()
            row = db.execute('SELECT * FROM interview_notifications WHERE notification_id=?',
                             (claim.notification_id,)).fetchone()
            if (row is None or row['lease_token'] != claim.lease_token
                    or row['state'] not in ('SENDING', 'UNKNOWN')):
                return
            next_attempt_at = row['next_attempt_at']
            if retryable:
                session = self.sessions._expire(db, self.sessions._get(db, row['session_id']), now)
                if session['state'] != 'RUNNING':
                    state = 'CANCELLED'
                elif row['attempts'] < self.max_attempts:
                    state = 'QUEUED'
                    delay = self.retry_base_s * 2 ** (row['attempts'] - 1)
                    if type(retry_after_s) in (int, float) and math.isfinite(retry_after_s) and retry_after_s >= 0:
                        delay = max(delay, retry_after_s)
                    next_attempt_at = now + delay
            db.execute('''UPDATE interview_notifications SET state=?,updated_at=?,message_id=?,
                next_attempt_at=?,lease_token=NULL,lease_until=NULL,dispatch_started_at=NULL
                WHERE notification_id=?''',
                       (state, now, message_id, next_attempt_at, row['notification_id']))

    async def dispatch(self, claim: Claim, adapter: NotificationAdapter) -> None:
        try:
            delivery = await storage_call(self._prepare, claim)
        except asyncio.CancelledError:
            await storage_call(self._finish, claim, 'UNKNOWN')
            raise
        if delivery is None:
            return
        try:
            accepted = await adapter.send(delivery)
        except NotAccepted as error:
            await storage_call(self._finish, claim, 'FAILED', retryable=error.retryable,
                               retry_after_s=error.retry_after_s)
        except asyncio.CancelledError:
            await storage_call(self._finish, claim, 'UNKNOWN')
            raise
        except Exception:
            await storage_call(self._finish, claim, 'UNKNOWN')
        else:
            if isinstance(accepted, Accepted) and isinstance(accepted.message_id, str) and accepted.message_id:
                await storage_call(self._finish, claim, 'SENT', message_id=accepted.message_id)
            else:
                await storage_call(self._finish, claim, 'UNKNOWN')
