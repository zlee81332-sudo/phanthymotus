"""Capabilities minted by an internal trusted input adapter, never by MCP callers.

No text, provider identity or token is persisted. The per-process signing key is
not a user credential; restarting invalidates old tokens. A durable event binding
prevents duplicate ingress events from moving to a newer scene or extending TTL.
"""
import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
import math
import re
import secrets

from .interview_session import SessionError
from .interview_notifications import InterviewContext
from .interview_tools import CandidateTurn


@dataclass(frozen=True)
class Scope:
    device_id: str
    tenant_id: str
    app_id: str
    source_id: str

    def __post_init__(self):
        if any(not isinstance(v, str) or not re.fullmatch(r'[A-Za-z0-9_.:/-]{1,128}', v)
               for v in (self.device_id, self.tenant_id, self.app_id, self.source_id)):
            raise ValueError('invalid fixed interview scope')

    def values(self):
        return [self.device_id, self.tenant_id, self.app_id, self.source_id]


@dataclass(frozen=True)
class VerifiedInput:
    """Internal adapter seam. Construct only after authenticating the real ingress."""
    source_id: str
    event_id: str
    occurred_at: float


class TurnAuthority:
    def __init__(self, sessions, scope, *, ttl_s=90):
        if not isinstance(scope, Scope) or type(ttl_s) is not int or not 1 <= ttl_s <= 90:
            raise ValueError('invalid input capability configuration')
        self.sessions = sessions
        self.scope = scope
        self.ttl_s = ttl_s
        self._key = secrets.token_bytes(32)
        with sessions._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS interview_input_bindings (
                event_digest TEXT PRIMARY KEY, session_id TEXT NOT NULL,
                version INTEGER NOT NULL, occurred_at REAL NOT NULL,
                issued_at REAL NOT NULL, expires_at REAL NOT NULL
            )''')
            db.execute('''CREATE TABLE IF NOT EXISTS interview_input_decisions (
                session_id TEXT NOT NULL, event_digest TEXT NOT NULL,
                kind TEXT NOT NULL CHECK(kind IN ('HELP','REVIEW')),
                PRIMARY KEY(session_id,event_digest)
            )''')

    def issue(self, event):
        """Internal only. Not an HTTP route, tool, or model-supplied identity claim."""
        now = self.sessions.clock()
        if (not isinstance(event, VerifiedInput) or event.source_id != self.scope.source_id
                or not isinstance(event.event_id, str) or not 1 <= len(event.event_id) <= 256
                or type(event.occurred_at) not in (int, float) or not math.isfinite(event.occurred_at)
                or not now - 30 <= event.occurred_at <= now + 5):
            raise SessionError('INVALID_INPUT')
        digest = hashlib.sha256(json.dumps([self.scope.values(), event.event_id], separators=(',', ':')).encode()).hexdigest()
        with self.sessions._transaction() as db:
            binding = db.execute('SELECT * FROM interview_input_bindings WHERE event_digest=?', (digest,)).fetchone()
            if binding is None:
                row = db.execute('''SELECT * FROM interview_sessions
                    WHERE device_id=? AND tenant_id=? AND app_id=? ORDER BY rowid DESC LIMIT 1 ''',
                    (self.scope.device_id, self.scope.tenant_id, self.scope.app_id)).fetchone()
                if row is None:
                    raise SessionError('NO_SESSION')
                row = self.sessions._expire(db, dict(row), now)
                # A delayed pre-start input must not become an in-exam notification.
                if row['state'] == 'RUNNING' and event.occurred_at < row['started_at']:
                    raise SessionError('INVALID_INPUT')
                db.execute('INSERT INTO interview_input_bindings VALUES (?,?,?,?,?,?)',
                           (digest, row['session_id'], row['version'], event.occurred_at, now,
                            min(now + self.ttl_s, event.occurred_at + self.ttl_s)))
                binding = db.execute('SELECT * FROM interview_input_bindings WHERE event_digest=?', (digest,)).fetchone()
            elif binding['occurred_at'] != event.occurred_at:
                raise SessionError('INPUT_CONFLICT')
            row = self.sessions._get(db, binding['session_id'])
            if row['version'] != binding['version'] or now >= binding['expires_at']:
                raise SessionError('STALE_INPUT')
            claims = {'scope': self.scope.values(), 'event': digest, 'session': row['session_id'],
                      'version': row['version'], 'iat': binding['issued_at'], 'exp': binding['expires_at']}
        encoded = base64.urlsafe_b64encode(json.dumps(claims, sort_keys=True, separators=(',', ':')).encode()).decode().rstrip('=')
        return encoded + '.' + hmac.new(self._key, encoded.encode(), hashlib.sha256).hexdigest()

    def verify(self, token):
        if not isinstance(token, str) or len(token) > 2048 or not re.fullmatch(r'[A-Za-z0-9_-]+\.[a-f0-9]{64}', token):
            raise SessionError('INVALID_TURN')
        encoded, signature = token.split('.')
        if not hmac.compare_digest(signature, hmac.new(self._key, encoded.encode(), hashlib.sha256).hexdigest()):
            raise SessionError('INVALID_TURN')
        try:
            claims = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
        except (ValueError, UnicodeError):
            raise SessionError('INVALID_TURN') from None
        now = self.sessions.clock()
        if (claims['scope'] != self.scope.values() or now < claims['iat'] or now >= claims['exp']):
            raise SessionError('STALE_INPUT')
        with self.sessions._transaction() as db:
            binding = db.execute('SELECT * FROM interview_input_bindings WHERE event_digest=?', (claims['event'],)).fetchone()
            row = self.sessions._get(db, claims['session'])
            if (binding is None or binding['session_id'] != row['session_id']
                    or binding['version'] != claims['version'] or row['version'] != claims['version']
                    or row['device_id'] != self.scope.device_id
                    or row['tenant_id'] != self.scope.tenant_id or row['app_id'] != self.scope.app_id):
                raise SessionError('STALE_INPUT')
        return CandidateTurn(InterviewContext(row['session_id'], self.scope.device_id, self.scope.tenant_id), claims['event'])

    def decide(self, turn, kind):
        # Claim first, then submit with a stable key. A crash permits retry of the
        # same kind, but never two kinds for one event. No queue success is claimed here.
        with self.sessions._transaction() as db:
            db.execute('INSERT OR IGNORE INTO interview_input_decisions VALUES (?,?,?)',
                       (turn.context.session_id, turn.event_id, kind))
            chosen = db.execute('SELECT kind FROM interview_input_decisions WHERE session_id=? AND event_digest=?',
                                (turn.context.session_id, turn.event_id)).fetchone()[0]
            if chosen != kind:
                raise SessionError('TURN_ALREADY_USED')
