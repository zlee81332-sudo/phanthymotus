import test from 'node:test';
import assert from 'node:assert/strict';
import {OperatorClient, operation} from './interview-management-client.mjs';
test('operator token only travels in header to fixed same-origin endpoint',async()=>{
    let observed;
    const client=new OperatorClient('synthetic-token',async(...args)=>{observed=args;return {ok:true,json:async()=>({role:'admin'})};});
    await client.request('/me');
    assert.equal(observed[0],'/api/interview-management/me');
    assert.equal(observed[1].headers.Authorization,'Bearer synthetic-token');
    assert.equal(observed[1].credentials,'omit');
    assert.equal(observed[1].redirect,'error');
    assert.equal(observed[1].cache,'no-store');
    for(const path of ['https://example.com/me','//evil/me','/sessions/../../event','/me?token=secret']) await assert.rejects(client.request(path),/INVALID_PATH/);
});
test('uncertain delivery retries same immutable operation and key',async()=>{
    const calls=[];const body={duration_s:60};const op=operation('/sessions/abc/configure',body,'stable-key');body.duration_s=120;
    const client=new OperatorClient('synthetic',async(path,options)=>{calls.push(options);if(calls.length===1)throw new Error('network');return {ok:true,json:async()=>({replayed:true})};});
    await assert.rejects(client.request(op.path,op.body,op.key),/network/);
    assert.equal((await client.request(op.path,op.body,op.key)).replayed,true);
    assert.equal(calls[0].body,calls[1].body);assert.equal(calls[0].headers['Idempotency-Key'],calls[1].headers['Idempotency-Key']);
    assert.equal(JSON.parse(calls[1].body).duration_s,60);
});
test('HTTP rejection is distinguishable from uncertain network result',async()=>{
    const client=new OperatorClient('synthetic',async()=>({ok:false,json:async()=>({detail:{code:'FORBIDDEN'}})}));
    await assert.rejects(client.request('/me'),e=>e.message==='FORBIDDEN' && e.definite===true);
});
