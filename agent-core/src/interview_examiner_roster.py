"""Persistent examiner roster fed by one-time Feishu binding codes.

The local operator issues a code, delivers it out of band, and the intended
examiner redeems it once from a private message. Only the app-scoped open_id,
the sender tenant reported by Feishu and the binding time are stored; codes are
kept as SHA-256 digests, never plaintext, and are invalidated after use.
"""
import hashlib
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from typing import Callable


class RosterError(ValueError):
    """Stable domain error code; safe to show in a local tool."""


class ExaminerRoster:
    def __init__(self, path, *, clock: Callable[[], float] = time.time, code_ttl_s: int = 900):
        if type(code_ttl_s) is not int or not 60 <= code_ttl_s <= 86400:
            raise ValueError('invalid binding code ttl')
        self.path = str(path)
        self.clock = clock
        self.code_ttl_s = code_ttl_s
        with self._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS interview_binding_codes (
                code_hash TEXT PRIMARY KEY,
                app_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                used_at REAL,
                bound_open_id TEXT
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS interview_examiners (
                app_id TEXT NOT NULL,
                open_id TEXT NOT NULL,
                sender_tenant TEXT NOT NULL,
                external INTEGER NOT NULL CHECK (external IN (0,1)),
                bound_at REAL NOT NULL,
                revoked_at REAL,
                PRIMARY KEY (app_id, open_id)
            )''')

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

    def issue_code(self, app_id):
        if not isinstance(app_id, str) or not re.fullmatch(r'cli_[A-Za-z0-9]+', app_id):
            raise RosterError('INVALID_APP')
        now = self.clock()
        code = secrets.token_urlsafe(18)
        digest = hashlib.sha256(code.encode()).hexdigest()
        with self._transaction() as db:
            # Only one usable code at a time; issuing a new one retires earlier unused codes.
            db.execute('UPDATE interview_binding_codes SET expires_at=? '
                       'WHERE used_at IS NULL AND expires_at>?', (now, now))
            db.execute('INSERT INTO interview_binding_codes VALUES (?,?,?,?,NULL,NULL)',
                       (digest, app_id, now, now + self.code_ttl_s))
        return code

    def redeem(self, code, app_id, open_id, sender_tenant, external):
        if (not isinstance(code, str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,64}', code)
                or not isinstance(app_id, str) or not re.fullmatch(r'cli_[A-Za-z0-9]+', app_id)
                or not isinstance(open_id, str) or not re.fullmatch(r'ou_[A-Za-z0-9_-]{1,128}', open_id)
                or not isinstance(sender_tenant, str) or not 1 <= len(sender_tenant) <= 256
                or type(external) is not bool):
            raise RosterError('INVALID_BINDING')
        digest = hashlib.sha256(code.encode()).hexdigest()
        now = self.clock()
        with self._transaction() as db:
            row = db.execute('SELECT * FROM interview_binding_codes WHERE code_hash=?',
                             (digest,)).fetchone()
            if row is None or row['app_id'] != app_id:
                raise RosterError('INVALID_CODE')
            if row['used_at'] is not None:
                raise RosterError('CODE_USED')
            if now >= row['expires_at']:
                raise RosterError('CODE_EXPIRED')
            db.execute('UPDATE interview_binding_codes SET used_at=?, bound_open_id=? '
                       'WHERE code_hash=?', (now, open_id, digest))
            db.execute('''INSERT INTO interview_examiners
                          (app_id,open_id,sender_tenant,external,bound_at,revoked_at)
                          VALUES (?,?,?,?,?,NULL)
                          ON CONFLICT(app_id,open_id) DO UPDATE SET
                              sender_tenant=excluded.sender_tenant,
                              external=excluded.external,
                              bound_at=excluded.bound_at,
                              revoked_at=NULL''',
                       (app_id, open_id, sender_tenant, int(external), now))
        return dict(app_id=app_id, open_id=open_id, sender_tenant=sender_tenant,
                    external=external, bound_at=now)

    def list_examiners(self, app_id=None):
        if app_id is not None and (not isinstance(app_id, str)
                                   or not re.fullmatch(r'cli_[A-Za-z0-9]+', app_id)):
            raise RosterError('INVALID_APP')
        with self._transaction() as db:
            if app_id is None:
                rows = db.execute('SELECT * FROM interview_examiners '
                                  'WHERE revoked_at IS NULL ORDER BY bound_at').fetchall()
            else:
                rows = db.execute('SELECT * FROM interview_examiners '
                                  'WHERE revoked_at IS NULL AND app_id=? ORDER BY bound_at',
                                  (app_id,)).fetchall()
        return [dict(row) for row in rows]

    def revoke(self, app_id, open_id):
        if (not isinstance(app_id, str) or not re.fullmatch(r'cli_[A-Za-z0-9]+', app_id)
                or not isinstance(open_id, str) or not re.fullmatch(r'ou_[A-Za-z0-9_-]{1,128}', open_id)):
            raise RosterError('INVALID_BINDING')
        now = self.clock()
        with self._transaction() as db:
            cursor = db.execute('UPDATE interview_examiners SET revoked_at=? '
                                'WHERE app_id=? AND open_id=? AND revoked_at IS NULL',
                                (now, app_id, open_id))
            if cursor.rowcount != 1:
                raise RosterError('NOT_BOUND')
