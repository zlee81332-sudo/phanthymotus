"""Offline-testable binding domain, with a fail-closed transport verifier seam.

No Feishu routes/tools are registered. The administrator authenticates before
calling issue(). A deployment-owned verifier must authenticate the raw transport
envelope and return every event field, including the submitted challenge, from
that authenticated payload. A JSON parser alone is NOT a verifier. This module
does not claim to implement Feishu's transport authentication.
"""

import hashlib
import hmac
import math
import secrets
import sqlite3
import uuid
from dataclasses import dataclass, field
from typing import Callable

from interview_session import Examiner, SessionError, SessionStore


@dataclass(frozen=True)
class BindingEvent:
    tenant_id: str
    app_id: str
    event_id: str
    examiner_ref: str
    occurred_at: float
    session_id: str
    device_id: str
    challenge_id: str
    token: str = field(repr=False)


class BindingService:
    def __init__(self, sessions: SessionStore, *, tenant_id: str, app_id: str,
                 examiners: frozenset[str], verifier: Callable[[bytes], BindingEvent],
                 ttl_s: int = 300, max_attempts: int = 5,
                 max_event_age_s: int = 300, future_skew_s: int = 30):
        if (not tenant_id or not app_id or not callable(verifier)
                or not isinstance(examiners, frozenset)
                or any(not isinstance(ref, str) or not ref for ref in examiners)):
            raise ValueError('invalid binding configuration')
        for value in (ttl_s, max_attempts, max_event_age_s):
            if type(value) is not int or value <= 0:
                raise ValueError('invalid binding limits')
        if type(future_skew_s) is not int or future_skew_s < 0:
            raise ValueError('invalid future clock skew')
        self.sessions = sessions
        self.tenant_id = tenant_id
        self.app_id = app_id
        self.examiners = examiners
        self.verifier = verifier
        self.ttl_s = ttl_s
        self.max_attempts = max_attempts
        self.max_event_age_s = max_event_age_s
        self.future_skew_s = future_skew_s
        with sessions._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS interview_binding_challenges (
                challenge_id TEXT PRIMARY KEY,
                session_id TEXT NOT NULL,
                device_id TEXT NOT NULL,
                tenant_id TEXT NOT NULL,
                app_id TEXT NOT NULL,
                token_digest TEXT NOT NULL,
                expires_at REAL NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL,
                consumed_at REAL,
                revoked_at REAL
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS interview_binding_events (
                tenant_id TEXT NOT NULL,
                app_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                challenge_id TEXT NOT NULL,
                outcome TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (tenant_id, app_id, event_id)
            )''')

    def issue(self, session_id: str, device_id: str) -> dict:
        """Trusted administrative entry only; returns the plaintext token once."""
        with self.sessions._transaction() as db:
            row = self.sessions._get(db, session_id)
            if row['tenant_id'] != self.tenant_id or row['device_id'] != device_id:
                raise SessionError('FORBIDDEN')
            if row['state'] != 'PENDING_BIND' or row['examiner_ref'] is not None:
                raise SessionError('CONFLICT')
            now = self.sessions.clock()
            db.execute('''UPDATE interview_binding_challenges SET revoked_at=?
                       WHERE session_id=? AND consumed_at IS NULL AND revoked_at IS NULL''',
                       (now, session_id))
            challenge_id = uuid.uuid4().hex
            token = secrets.token_urlsafe(32)
            expires_at = now + self.ttl_s
            db.execute('''INSERT INTO interview_binding_challenges
                (challenge_id,session_id,device_id,tenant_id,app_id,token_digest,
                 expires_at,max_attempts) VALUES (?,?,?,?,?,?,?,?)''',
                       (challenge_id, session_id, device_id, self.tenant_id, self.app_id,
                        hashlib.sha256(token.encode()).hexdigest(), expires_at, self.max_attempts))
            return {'challenge_id': challenge_id, 'token': token,
                    'session_id': session_id, 'device_id': device_id, 'expires_at': expires_at}

    def _verified(self, envelope: bytes) -> BindingEvent:
        if not isinstance(envelope, bytes) or not 0 < len(envelope) <= 65536:
            raise SessionError('INVALID_EVENT')
        try:
            event = self.verifier(envelope)
        except Exception:
            raise SessionError('INVALID_EVENT') from None
        if not isinstance(event, BindingEvent):
            raise SessionError('INVALID_EVENT')
        for field in ('tenant_id', 'app_id', 'event_id', 'examiner_ref', 'session_id',
                      'device_id', 'challenge_id', 'token'):
            value = getattr(event, field)
            if not isinstance(value, str) or not value or len(value) > 1024:
                raise SessionError('INVALID_EVENT')
        if (type(event.occurred_at) not in (int, float)
                or not math.isfinite(event.occurred_at)):
            raise SessionError('INVALID_EVENT')
        if (event.tenant_id != self.tenant_id or event.app_id != self.app_id
                or event.examiner_ref not in self.examiners):
            raise SessionError('FORBIDDEN')
        now = self.sessions.clock()
        if not now - self.max_event_age_s <= event.occurred_at <= now + self.future_skew_s:
            raise SessionError('STALE_EVENT')
        return event

    def redeem(self, envelope: bytes) -> dict:
        """Authenticate first, then atomically record replay key, consume and bind."""
        event = self._verified(envelope)
        outcome = 'BOUND'
        bound = None
        with self.sessions._transaction() as db:
            now = self.sessions.clock()
            # Recheck after lock acquisition: a concurrent writer can delay us.
            if not now - self.max_event_age_s <= event.occurred_at <= now + self.future_skew_s:
                raise SessionError('STALE_EVENT')
            try:
                db.execute('INSERT INTO interview_binding_events VALUES (?,?,?,?,?,?)',
                           (event.tenant_id, event.app_id, event.event_id,
                            event.challenge_id, 'PROCESSING', now))
            except sqlite3.IntegrityError:
                raise SessionError('REPLAY') from None
            challenge = db.execute('''SELECT * FROM interview_binding_challenges
                                    WHERE challenge_id=?''', (event.challenge_id,)).fetchone()
            if challenge is None:
                outcome = 'INVALID_CHALLENGE'
            elif (challenge['tenant_id'] != event.tenant_id or challenge['app_id'] != event.app_id
                  or challenge['session_id'] != event.session_id
                  or challenge['device_id'] != event.device_id):
                outcome = 'CONTEXT_MISMATCH'
            elif challenge['consumed_at'] is not None or challenge['revoked_at'] is not None:
                outcome = 'CHALLENGE_USED'
            elif now >= challenge['expires_at']:
                outcome = 'CHALLENGE_EXPIRED'
            elif challenge['attempts'] >= challenge['max_attempts']:
                outcome = 'CHALLENGE_LOCKED'
            elif not hmac.compare_digest(challenge['token_digest'],
                                         hashlib.sha256(event.token.encode()).hexdigest()):
                db.execute('''UPDATE interview_binding_challenges SET attempts=attempts+1
                            WHERE challenge_id=?''', (event.challenge_id,))
                outcome = 'INVALID_CHALLENGE'
            else:
                try:
                    bound = self.sessions._bind(db, event.session_id,
                                               Examiner(event.tenant_id, event.examiner_ref, event.app_id))
                except SessionError as exc:
                    outcome = str(exc)
                else:
                    db.execute('''UPDATE interview_binding_challenges SET consumed_at=?
                                WHERE challenge_id=?''', (now, event.challenge_id))
                    self.sessions._event(db, bound, 'BOUND', now)
            db.execute('''UPDATE interview_binding_events SET outcome=?
                        WHERE tenant_id=? AND app_id=? AND event_id=?''',
                       (outcome, event.tenant_id, event.app_id, event.event_id))
        # Raise after commit so failed attempts and replay records survive errors.
        if outcome != 'BOUND':
            raise SessionError(outcome)
        return bound
