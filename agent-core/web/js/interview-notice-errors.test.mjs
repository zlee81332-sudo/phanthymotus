import test from 'node:test';import assert from 'node:assert/strict';
import {noticeErrorMessage} from './interview-notice-errors.mjs';
const body=code=>({detail:{code:'TEST_AUTHENTICATION_FAILED',diagnostic:{code}}});
test('unknown authentication code does not blame the secret',()=>{const message=noticeErrorMessage(body(21001));assert.match(message,/21001/);assert.doesNotMatch(message,/Secret|核对/);});
test('missing parameter and app status point to different causes',()=>{assert.match(noticeErrorMessage(body(20063)),/接入代码/);assert.match(noticeErrorMessage(body(20069)),/启用/);assert.match(noticeErrorMessage(body(20002)),/App ID 和 App Secret/);});
test('provider text and nonnumeric injected code never reach the UI',()=>{const message=noticeErrorMessage({detail:{code:'TEST_AUTHENTICATION_FAILED',diagnostic:{code:'injected-secret',error_description:'private text'}}});assert.doesNotMatch(message,/injected|private/);});

test('invalid_scope points to permissions rather than App Secret',()=>{const data=body(21001);data.detail.diagnostic.error='invalid_scope';const message=noticeErrorMessage(data);assert.match(message,/scope/);assert.doesNotMatch(message,/Secret/);});
test('missing send scope is reported before a send attempt',()=>{const message=noticeErrorMessage({detail:{code:'TEST_SEND_SCOPE_MISSING'}});assert.match(message,/发送消息权限/);});
