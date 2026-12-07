"""Trusted operator management, separate from candidate tools and Dashboard auth.

Opaque per-operator tokens are supplied by managed deployment configuration as
SHA-256 digests. Administrator-confirmed binding is the trusted-list alternative
to Feishu challenge redemption; it does not claim to authenticate Feishu events.
"""

from dataclasses import dataclass
import hashlib
import hmac
import json
import math
from pathlib import Path
import re

from .interview_session import Examiner, SessionError, SessionStore
from .interview_examiner_roster import ExaminerRoster


@dataclass(frozen=True)
class Principal:
    principal_id: str
    role: str
    tenant_id: str
    app_id: str
    examiner_ref: str
    devices: frozenset[str]


class OperatorRegistry:
    def __init__(self, records):
        if not isinstance(records, list) or not 1 <= len(records) <= 128:
            raise ValueError('invalid interview principals')
        self._by_id = {}
        self._credentials = []
        digests = set()
        for record in records:
            fields = {'principal_id', 'role', 'tenant_id', 'app_id', 'examiner_ref', 'devices', 'token_sha256'}
            if not isinstance(record, dict) or set(record) != fields:
                raise ValueError('invalid interview principal fields')
            identifier, digest = record['principal_id'], record['token_sha256']
            devices = record['devices']
            if (not isinstance(identifier, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,64}', identifier)
                    or identifier in self._by_id or not isinstance(digest, str)
                    or not re.fullmatch(r'[a-f0-9]{64}', digest) or digest in digests
                    or record['role'] not in ('admin', 'examiner')
                    or any(not isinstance(record[k], str) or not record[k] or len(record[k]) > 256
                           for k in ('tenant_id', 'app_id'))
                    or not isinstance(record['examiner_ref'], str)
                    or (record['role'] == 'examiner' and not record['examiner_ref'])
                    or not isinstance(devices, list) or not 1 <= len(devices) <= 64
                    or any(not isinstance(device, str) or not device or len(device) > 128 for device in devices)):
                raise ValueError('invalid interview principal')
            principal = Principal(identifier, record['role'], record['tenant_id'], record['app_id'],
                                  record['examiner_ref'], frozenset(devices))
            self._by_id[identifier] = principal
            self._credentials.append((digest, principal))
            digests.add(digest)

    def authenticate(self, token):
        if not isinstance(token, str) or not 32 <= len(token) <= 256:
            raise SessionError('UNAUTHORIZED')
        digest = hashlib.sha256(token.encode()).hexdigest()
        matched = None
        for expected, principal in self._credentials:
            if hmac.compare_digest(expected, digest):
                matched = principal
        if matched is None:
            raise SessionError('UNAUTHORIZED')
        return matched

    def assert_current(self, principal):
        if not isinstance(principal, Principal) or self._by_id.get(principal.principal_id) is not principal:
            raise SessionError('FORBIDDEN')


class ManagementService:
    ACTIONS = {
        'CREATE': ('admin', {'device_id'}), 'BIND': ('admin', {'examiner_id'}),
        'CONFIGURE': ('examiner', {'duration_s'}), 'START': ('examiner', set()),
        'END': ('examiner', set()), 'VOID': ('admin', set()),
    }

    def __init__(self, sessions, registry, *, examiner_self_service=False):
        if type(examiner_self_service) is not bool:
            raise ValueError("invalid examiner self-service flag")
        self.examiner_self_service = examiner_self_service
        if examiner_self_service:
            ExaminerRoster(sessions.path)
        self.sessions = sessions
        self.registry = registry
        with sessions._transaction() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS interview_management_requests (
                principal_id TEXT NOT NULL, request_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL, action TEXT NOT NULL, session_id TEXT,
                applied_version INTEGER, outcome TEXT NOT NULL, created_at REAL NOT NULL,
                PRIMARY KEY(principal_id,request_id)
            )''')

    def _require_enrolled(self, db, principal):
        # Use the session transaction and database: revoke and CREATE/START serialize.
        # sender_tenant belongs to the person; principal.tenant_id owns the app.
        if db.execute('SELECT 1 FROM interview_examiners WHERE app_id=? AND open_id=? '
                      'AND revoked_at IS NULL', (principal.app_id, principal.examiner_ref)).fetchone() is None:
            raise SessionError('EXAMINER_NOT_BOUND')

    def profile(self, principal):
        self.registry.assert_current(principal)
        enrolled = False
        if self.examiner_self_service and principal.role == 'examiner':
            with self.sessions._transaction() as db:
                try:
                    self._require_enrolled(db, principal)
                    enrolled = True
                except SessionError:
                    pass
        return {'principal_id': principal.principal_id, 'role': principal.role,
                'devices': sorted(principal.devices),
                'can_create': principal.role == 'admin' or enrolled}

    def _scope(self, db, principal, session_id):
        self.registry.assert_current(principal)
        row = self.sessions._get(db, session_id)
        if (row['tenant_id'] != principal.tenant_id or row['app_id'] != principal.app_id
                or row['device_id'] not in principal.devices):
            raise SessionError('FORBIDDEN')
        if principal.role == 'examiner':
            self.sessions._authorize(row, Examiner(principal.tenant_id, principal.examiner_ref, principal.app_id))
        return row

    @staticmethod
    def _public(row, now):
        fields = ('session_id', 'device_id', 'state', 'duration_s', 'started_at', 'deadline_at', 'ended_at', 'version')
        return {**{name: row[name] for name in fields}, 'examiner_bound': bool(row['examiner_ref']),
                'remaining_s': max(0, math.ceil(row['deadline_at'] - now)) if row['state'] == 'RUNNING' else 0}

    def status(self, principal, session_id):
        with self.sessions._transaction() as db:
            now = self.sessions.clock()
            row = self.sessions._expire(db, self._scope(db, principal, session_id), now)
            return self._public(row, now)

    def list_sessions(self, principal):
        self.registry.assert_current(principal)
        with self.sessions._transaction() as db:
            placeholders = ','.join('?' for _ in principal.devices)
            query = f'''SELECT * FROM interview_sessions WHERE tenant_id=? AND app_id=?
                        AND device_id IN ({placeholders})'''
            args = [principal.tenant_id, principal.app_id, *sorted(principal.devices)]
            if principal.role == 'examiner':
                query += ' AND examiner_ref=? AND examiner_app_id=?'
                args.extend([principal.examiner_ref, principal.app_id])
            rows = db.execute(query + ' ORDER BY rowid DESC LIMIT 100', args).fetchall()
            now = self.sessions.clock()
            return [self._public(self.sessions._expire(db, dict(row), now), now) for row in rows]

    def examiners(self, principal):
        self.registry.assert_current(principal)
        if principal.role != 'admin':
            raise SessionError('FORBIDDEN')
        return [{'principal_id': p.principal_id, 'devices': sorted(p.devices & principal.devices)}
                for p in self.registry._by_id.values()
                if p.role == 'examiner' and p.tenant_id == principal.tenant_id
                and p.app_id == principal.app_id and p.devices & principal.devices]

    def _save_receipt(self, db, principal, request_id, fingerprint, action, row, outcome, now):
        db.execute('INSERT INTO interview_management_requests VALUES (?,?,?,?,?,?,?,?)',
                   (principal.principal_id, request_id, fingerprint, action,
                    row['session_id'] if row else None, row['version'] if row else None, outcome, now))

    def command(self, principal, action, arguments, request_id, session_id=None):
        self.registry.assert_current(principal)
        if not isinstance(action, str) or action not in self.ACTIONS:
            raise SessionError('INVALID_ACTION')
        role, fields = self.ACTIONS[action]
        if principal.role != role and not (action == 'CREATE' and principal.role == 'examiner'
                                                and self.examiner_self_service):
            raise SessionError('FORBIDDEN')
        if not isinstance(arguments, dict) or set(arguments) != fields:
            raise SessionError('INVALID_ARGUMENTS')
        if (not isinstance(request_id, str) or not request_id.strip() or request_id != request_id.strip()
                or len(request_id) > 128 or any(ord(char) < 32 for char in request_id)):
            raise SessionError('INVALID_REQUEST_ID')
        if action == 'CREATE' and (not isinstance(arguments['device_id'], str)
                                   or arguments['device_id'] not in principal.devices):
            raise SessionError('FORBIDDEN')
        if action == 'CONFIGURE' and type(arguments['duration_s']) is not int:
            raise SessionError('INVALID_DURATION')
        target = self.registry._by_id.get(arguments['examiner_id']) if action == 'BIND' and isinstance(arguments['examiner_id'], str) else None
        fingerprint = hashlib.sha256(json.dumps({
            'action': action, 'arguments': arguments, 'session_id': session_id,
            'actor': [principal.principal_id, principal.role, principal.tenant_id,
                      principal.app_id, principal.examiner_ref],
            'binding_target': [target.tenant_id, target.app_id, target.examiner_ref] if target else None,
        }, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        error = None
        response = None
        with self.sessions._transaction() as db:
            now = self.sessions.clock()
            if self.examiner_self_service and principal.role == 'examiner' and action != 'END':
                self._require_enrolled(db, principal)
            row = None if action == 'CREATE' else self._scope(db, principal, session_id)
            if action == 'BIND' and (target is None or target.role != 'examiner'
                                     or target.tenant_id != principal.tenant_id or target.app_id != principal.app_id
                                     or row['device_id'] not in target.devices):
                raise SessionError('FORBIDDEN')
            if action == 'BIND' and self.examiner_self_service:
                self._require_enrolled(db, target)
            if row is not None:
                row = self.sessions._expire(db, row, now)
            previous = db.execute('''SELECT * FROM interview_management_requests
                WHERE principal_id=? AND request_id=?''', (principal.principal_id, request_id)).fetchone()
            if previous is not None:
                if previous['fingerprint'] != fingerprint:
                    error = 'REQUEST_ID_CONFLICT'
                elif previous['outcome'] != 'OK':
                    error = previous['outcome']
                else:
                    row = self.sessions._expire(db, self._scope(db, principal, previous['session_id']), now)
                    response = {'ok': True, 'replayed': True, 'applied_version': previous['applied_version'],
                                'session': self._public(row, now)}
            else:
                db.execute('SAVEPOINT management_action')
                actor = Examiner(principal.tenant_id, principal.examiner_ref, principal.app_id)
                try:
                    if action == 'CREATE':
                        row = self.sessions._create_pending(db, arguments['device_id'], principal.tenant_id, now, principal.app_id)
                        if principal.role == 'examiner':
                            row = self.sessions._bind(db, row['session_id'], actor)
                            self.sessions._event(db, row, 'BOUND', now)
                    elif action == 'BIND':
                        row = self.sessions._bind(db, session_id, Examiner(target.tenant_id, target.examiner_ref, target.app_id))
                        self.sessions._event(db, row, 'BOUND', now)
                    elif action == 'CONFIGURE':
                        row = self.sessions._configure(db, session_id, actor, arguments['duration_s'])
                    elif action == 'START':
                        if row['state'] in ('EXPIRED', 'ENDED'):
                            raise SessionError('CONFLICT')
                        row = self.sessions._start(db, session_id, actor, now)
                    elif action == 'END':
                        if self.examiner_self_service and row['state'] in ('PENDING_BIND', 'READY'):
                            row = self.sessions._void(db, session_id, now)
                        else:
                            row = self.sessions._end(db, session_id, actor, now)
                    else:
                        row = self.sessions._void(db, session_id, now)
                except SessionError as exc:
                    db.execute('ROLLBACK TO management_action')
                    error = str(exc)
                    if action == 'CREATE':
                        row = None
                    elif row is not None:
                        row = self.sessions._get(db, row['session_id'])
                db.execute('RELEASE management_action')
                self._save_receipt(db, principal, request_id, fingerprint, action, row, error or 'OK', now)
                if error is None:
                    response = {'ok': True, 'replayed': False, 'applied_version': row['version'],
                                'session': self._public(row, now)}
        if error:
            raise SessionError(error)
        return response


def from_config(settings):
    if settings is None:
        return None
    if not isinstance(settings, dict) or type(settings.get('enabled', False)) is not bool:
        raise ValueError('invalid interview management enabled flag')
    if not settings.get('enabled', False):
        return None
    path = settings.get('db_path')
    if not isinstance(path, str) or not path:
        raise ValueError('missing interview management database')
    registry = OperatorRegistry(settings.get('principals'))
    return ManagementService(SessionStore(Path(path)), registry,
                             examiner_self_service=settings.get('examiner_self_service', False))


def check_runtime_database(service, runtime):
    if service is not None and runtime is not None:
        if Path(service.sessions.path).resolve() != Path(runtime.sessions.path).resolve():
            raise ValueError('interview management and candidate runtime must share one database')


def check_dashboard_token(service, token):
    if service is not None and token:
        digest = hashlib.sha256(token.encode()).hexdigest()
        if any(hmac.compare_digest(expected, digest) for expected, _ in service.registry._credentials):
            raise ValueError('interview operator token must differ from Dashboard token')
