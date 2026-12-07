"""Internal interview state storage; not an Agent tool or authentication boundary.

Callers must authenticate and authorize operators before invoking management
methods. Binding uses verified events or ManagementService's authenticated admin
confirmation of a configured identity. bind_verified is a low-level fixture seam.
Timestamps are UTC Unix seconds; clocks are injectable for tests.
"""

import math
import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


class SessionError(ValueError):
    """Stable domain error code, safe for a future adapter to translate."""


@dataclass(frozen=True)
class Examiner:
    """Identity supplied by a trusted adapter, never parsed from model arguments."""

    tenant_id: str
    examiner_ref: str
    app_id: str = ''


class SessionStore:
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time,
                 min_duration_s: int = 1, max_duration_s: int = 86400):
        if not (type(min_duration_s) is int and type(max_duration_s) is int
                and 0 < min_duration_s <= max_duration_s):
            raise ValueError('invalid duration bounds')
        self.path = str(path)
        self.clock = clock
        self.bounds = min_duration_s, max_duration_s
        with self._transaction() as db:
            schema = '''
                CREATE TABLE IF NOT EXISTS interview_sessions (
                    session_id TEXT PRIMARY KEY,
                    device_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    app_id TEXT NOT NULL DEFAULT '',
                    examiner_ref TEXT,
                    examiner_app_id TEXT NOT NULL DEFAULT '',
                    duration_s INTEGER,
                    state TEXT NOT NULL CHECK (state IN
                        ('PENDING_BIND','READY','RUNNING','EXPIRED','ENDED')),
                    started_at REAL,
                    deadline_at REAL,
                    ended_at REAL,
                    version INTEGER NOT NULL DEFAULT 0
                );
                CREATE UNIQUE INDEX IF NOT EXISTS interview_active_device
                    ON interview_sessions(device_id)
                    WHERE state IN ('PENDING_BIND','READY','RUNNING');
                CREATE INDEX IF NOT EXISTS interview_running_deadline
                    ON interview_sessions(deadline_at) WHERE state='RUNNING';
                CREATE TABLE IF NOT EXISTS interview_events (
                    session_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (session_id, event_type)
                );
            '''
            for statement in schema.split(';'):
                if statement.strip():
                    db.execute(statement)
            columns = {row['name'] for row in db.execute('PRAGMA table_info(interview_sessions)')}
            for column in ('examiner_app_id', 'app_id'):
                if column not in columns:
                    db.execute(f"ALTER TABLE interview_sessions ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            db.execute("UPDATE interview_sessions SET app_id=examiner_app_id WHERE app_id='' AND examiner_app_id<>''")

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _get(db, session_id):
        row = db.execute('SELECT * FROM interview_sessions WHERE session_id=?',
                         (session_id,)).fetchone()
        if row is None:
            raise SessionError('NO_SESSION')
        return dict(row)

    @staticmethod
    def _authorize(row, actor):
        if (not isinstance(actor, Examiner) or not actor.examiner_ref
                or actor.tenant_id != row['tenant_id']
                or actor.examiner_ref != row['examiner_ref']
                or actor.app_id != row['examiner_app_id']):
            raise SessionError('FORBIDDEN')

    @staticmethod
    def _event(db, row, kind, now):
        db.execute('INSERT OR IGNORE INTO interview_events VALUES (?, ?, ?, ?)',
                   (row['session_id'], kind, row['version'], now))

    def _expire(self, db, row, now):
        if row['state'] == 'RUNNING' and now >= row['deadline_at']:
            db.execute('''UPDATE interview_sessions SET state='EXPIRED',
                       ended_at=deadline_at, version=version+1 WHERE session_id=?''',
                       (row['session_id'],))
            row = self._get(db, row['session_id'])
            self._event(db, row, 'EXPIRED', now)
            self._cancel_pending_notifications(db, row['session_id'], now)
        return row

    @staticmethod
    def _cancel_pending_notifications(db, session_id, now):
        # The notification module is optional until its schema has been installed.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='interview_notifications'").fetchone():
            db.execute('''UPDATE interview_notifications SET state='CANCELLED', updated_at=?,
                       lease_token=NULL, lease_until=NULL WHERE session_id=?
                       AND (state='QUEUED' OR (state='SENDING' AND dispatch_started_at IS NULL))''',
                       (now, session_id))

    def create_pending(self, device_id: str, tenant_id: str, app_id: str = '') -> dict:
        """Trusted administrative initialization; binding challenges are issued separately."""
        with self._transaction() as db:
            return self._create_pending(db, device_id, tenant_id, self.clock(), app_id)

    def _create_pending(self, db, device_id, tenant_id, now, app_id=''):
        if not device_id or not tenant_id:
            raise SessionError('INVALID_CONTEXT')
        for old in db.execute('''SELECT * FROM interview_sessions
                                  WHERE device_id=? AND state='RUNNING' ''', (device_id,)):
            self._expire(db, dict(old), now)
        session_id = uuid.uuid4().hex
        try:
            db.execute('''INSERT INTO interview_sessions
                       (session_id,device_id,tenant_id,app_id,state)
                       VALUES (?,?,?,?,'PENDING_BIND')''',
                       (session_id, device_id, tenant_id, app_id))
        except sqlite3.IntegrityError as exc:
            raise SessionError('CONFLICT') from exc
        return self._get(db, session_id)

    def bind_verified(self, session_id: str, actor: Examiner) -> dict:
        """Internal fixture seam; trusted services enforce binding authorization."""
        with self._transaction() as db:
            return self._bind(db, session_id, actor)

    def _bind(self, db, session_id, actor):
        row = self._get(db, session_id)
        if (not isinstance(actor, Examiner) or actor.tenant_id != row['tenant_id']
                or not actor.examiner_ref or (row['app_id'] and row['app_id'] != actor.app_id)):
            raise SessionError('FORBIDDEN')
        if row['state'] != 'PENDING_BIND' or row['examiner_ref'] is not None:
            raise SessionError('CONFLICT')
        db.execute('''UPDATE interview_sessions SET examiner_ref=?, examiner_app_id=?,app_id=?,
                   version=version+1 WHERE session_id=?''',
                   (actor.examiner_ref, actor.app_id, actor.app_id, session_id))
        return self._get(db, session_id)

    def configure(self, session_id: str, actor: Examiner, duration_s: int) -> dict:
        with self._transaction() as db:
            return self._configure(db, session_id, actor, duration_s)

    def _configure(self, db, session_id, actor, duration_s):
        if type(duration_s) is not int or not self.bounds[0] <= duration_s <= self.bounds[1]:
            raise SessionError('INVALID_DURATION')
        row = self._get(db, session_id)
        self._authorize(row, actor)
        if row['state'] not in ('PENDING_BIND', 'READY'):
            raise SessionError('CONFLICT')
        db.execute('''UPDATE interview_sessions SET duration_s=?, state='READY',
                       version=version+1 WHERE session_id=?''', (duration_s, session_id))
        return self._get(db, session_id)

    def start(self, session_id: str, actor: Examiner) -> dict:
        with self._transaction() as db:
            return self._start(db, session_id, actor, self.clock())

    def _start(self, db, session_id, actor, now):
        row = self._get(db, session_id)
        self._authorize(row, actor)
        row = self._expire(db, row, now)
        if row['state'] in ('RUNNING', 'EXPIRED'):
            return row  # Retries cannot reset a deadline or restart a completed run.
        if row['state'] != 'READY':
            raise SessionError('CONFLICT')
        db.execute('''UPDATE interview_sessions SET state='RUNNING', started_at=?,
                       deadline_at=?, version=version+1 WHERE session_id=?''',
                       (now, now + row['duration_s'], session_id))
        row = self._get(db, session_id)
        self._event(db, row, 'STARTED', now)
        return row

    def status(self, session_id: str) -> dict:
        """Internal result; the future tool must enforce device/session scope and redact."""
        with self._transaction() as db:
            now = self.clock()
            row = self._expire(db, self._get(db, session_id), now)
            row['remaining_s'] = (max(0, math.ceil(row['deadline_at'] - now))
                                  if row['state'] == 'RUNNING' else 0)
            return row

    def end(self, session_id: str, actor: Examiner) -> dict:
        with self._transaction() as db:
            return self._end(db, session_id, actor, self.clock())

    def _end(self, db, session_id, actor, now):
        row = self._get(db, session_id)
        self._authorize(row, actor)
        row = self._expire(db, row, now)
        if row['state'] in ('EXPIRED', 'ENDED'):
            return row
        if row['state'] != 'RUNNING':
            raise SessionError('CONFLICT')
        db.execute('''UPDATE interview_sessions SET state='ENDED', ended_at=?,
                       version=version+1 WHERE session_id=?''', (now, session_id))
        row = self._get(db, session_id)
        self._event(db, row, 'ENDED', now)
        self._cancel_pending_notifications(db, session_id, now)
        return row

    def _void(self, db, session_id, now):
        """Trusted operator cancellation; caller enforces role and ownership scope."""
        row = self._expire(db, self._get(db, session_id), now)
        if row['state'] in ('EXPIRED', 'ENDED'):
            return row
        db.execute("UPDATE interview_sessions SET state='ENDED',ended_at=?,version=version+1 WHERE session_id=?",
                   (now, session_id))
        row = self._get(db, session_id)
        self._event(db, row, 'VOIDED', now)
        self._cancel_pending_notifications(db, session_id, now)
        return row

    def expire(self, session_id: str, version: int) -> dict:
        """Internal scheduler callback; caller authenticates the scheduler identity."""
        with self._transaction() as db:
            row = self._get(db, session_id)
            if row['version'] == version:
                row = self._expire(db, row, self.clock())
            return row

    def recover(self) -> list[dict]:
        """Converge overdue runs and return future runs for scheduler reconciliation."""
        with self._transaction() as db:
            now = self.clock()
            rows = db.execute("SELECT * FROM interview_sessions WHERE state='RUNNING'").fetchall()
            remaining = []
            for row in rows:
                updated = self._expire(db, dict(row), now)
                if updated['state'] == 'RUNNING':
                    remaining.append(updated)
            return remaining

    def sweep_due(self, *, batch_size: int = 256) -> dict:
        """Internal lifecycle scan, bounded transaction; no operator/candidate tool.

        Deadline, terminal transition, event and pending-message cancellation
        commit together. Never modifies future deadlines or starts READY scenes.
        """
        if type(batch_size) is not int or not 1 <= batch_size <= 4096:
            raise ValueError('invalid lifecycle batch size')
        with self._transaction() as db:
            now = self.clock()
            rows = db.execute("""SELECT * FROM interview_sessions
                WHERE state='RUNNING' AND deadline_at<=?
                ORDER BY deadline_at,session_id LIMIT ?""", (now, batch_size + 1)).fetchall()
            for row in rows[:batch_size]:
                self._expire(db, dict(row), now)
            return {'expired': min(len(rows), batch_size), 'has_more': len(rows) > batch_size}
