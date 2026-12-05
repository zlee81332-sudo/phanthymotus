"""Opt-in operator API. Every route verifies its own per-operator bearer token.

No token in query parameters/cookies and no identity or role from request bodies.
The candidate tool registry never includes these endpoints.
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from interview_management import ManagementService
from interview_session import SessionError

router = APIRouter(prefix='/interview-management', tags=['interview-management'])


def _error(error):
    code = str(error)
    status = {'UNAUTHORIZED': 401, 'FORBIDDEN': 403, 'NO_SESSION': 404,
              'INVALID_ARGUMENTS': 422, 'INVALID_DURATION': 422, 'INVALID_REQUEST_ID': 422}.get(code, 409)
    return HTTPException(status, detail={'ok': False, 'code': code})


def operator(request: Request):
    service = getattr(request.app.state, 'interview_management', None)
    if not isinstance(service, ManagementService):
        raise HTTPException(404, detail='Not found')
    header = request.headers.get('authorization', '')
    if not header.startswith('Bearer '):
        raise _error(SessionError('UNAUTHORIZED'))
    try:
        return service, service.registry.authenticate(header[7:])
    except SessionError as error:
        raise _error(error) from None


Operator = Annotated[tuple, Depends(operator)]
RequestID = Annotated[str, Header(alias='Idempotency-Key', min_length=1, max_length=128)]


class EmptyBody(BaseModel):
    model_config = ConfigDict(extra='forbid')


class CreateBody(EmptyBody):
    device_id: StrictStr = Field(min_length=1, max_length=128)


class BindBody(EmptyBody):
    examiner_id: StrictStr = Field(min_length=1, max_length=64)


class ConfigureBody(EmptyBody):
    duration_s: StrictInt


def _command(op, action, body, request_id, session_id=None):
    service, principal = op
    try:
        return service.command(principal, action, body.model_dump(), request_id, session_id)
    except SessionError as error:
        raise _error(error) from None


@router.get('/me')
def me(op: Operator):
    _, principal = op
    return {'principal_id': principal.principal_id, 'role': principal.role, 'devices': sorted(principal.devices)}


@router.get('/examiners')
def examiners(op: Operator):
    service, principal = op
    try:
        return {'examiners': service.examiners(principal)}
    except SessionError as error:
        raise _error(error) from None


@router.get('/sessions')
def sessions(op: Operator):
    service, principal = op
    return {'sessions': service.list_sessions(principal)}


@router.get('/sessions/{session_id}')
def status(session_id: str, op: Operator):
    service, principal = op
    try:
        return {'session': service.status(principal, session_id)}
    except SessionError as error:
        raise _error(error) from None


@router.post('/sessions')
def create(body: CreateBody, op: Operator, request_id: RequestID):
    return _command(op, 'CREATE', body, request_id)


@router.post('/sessions/{session_id}/bind')
def bind(session_id: str, body: BindBody, op: Operator, request_id: RequestID):
    return _command(op, 'BIND', body, request_id, session_id)


@router.post('/sessions/{session_id}/configure')
def configure(session_id: str, body: ConfigureBody, op: Operator, request_id: RequestID):
    return _command(op, 'CONFIGURE', body, request_id, session_id)


@router.post('/sessions/{session_id}/start')
def start(session_id: str, body: EmptyBody, op: Operator, request_id: RequestID):
    return _command(op, 'START', body, request_id, session_id)


@router.post('/sessions/{session_id}/end')
def end(session_id: str, body: EmptyBody, op: Operator, request_id: RequestID):
    return _command(op, 'END', body, request_id, session_id)


@router.post('/sessions/{session_id}/void')
def void(session_id: str, body: EmptyBody, op: Operator, request_id: RequestID):
    return _command(op, 'VOID', body, request_id, session_id)
