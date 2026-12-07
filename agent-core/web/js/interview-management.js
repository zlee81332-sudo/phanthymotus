import {OperatorClient, operation} from './interview-management-client.mjs';
const $ = id => document.getElementById(id);
const states = {PENDING_BIND:'待确认考官', READY:'待开始', RUNNING:'进行中', EXPIRED:'已到期', ENDED:'已结束'};
const errors = {EXAMINER_NOT_BOUND:'请先联系管理员完成飞书考官绑定或恢复名册授权。',UNAUTHORIZED:'令牌无效或已撤销，请重新登录。', FORBIDDEN:'该账号无权执行此操作，请刷新场次。', CONFLICT:'场次状态已变化，请刷新后查看。', DEVICE_BUSY:'该机器人已有未结束的场次。', NO_SESSION:'场次不存在或不可见。', INVALID_DURATION:'时长不符合服务端限制。', REQUEST_ID_CONFLICT:'操作编号冲突，请重新登录后核查场次。', HTTP_404:'管理接口未启用，或场次不存在。'};
const stateLabel = scene => scene.state==='PENDING_BIND' && scene.examiner_bound ? '待设时' : states[scene.state] || scene.state;
let client, me, sessions = [], examiners = [], pending, busy = false;
function message(text) { $('message').textContent = text; }
function options(id, items) { $(id).replaceChildren(...items.map(([value,label]) => {const o=document.createElement('option');o.value=value;o.textContent=label;return o;})); }
function lock(value) { busy=value; document.querySelectorAll('button,input,select').forEach(e => {e.disabled=value || Boolean(pending);}); $('logout').disabled=value; $('retry').disabled=value; }
function reset() { client = undefined; me=undefined; sessions=[]; examiners=[]; pending=undefined; $('token').value=''; $('workspace').hidden=true; $('login').hidden=false; $('retry').hidden=true; $('identity').textContent=''; options('sessions',[]); options('device',[]); options('examiner',[]); $('scene').hidden=true; for(const id of ['scene-device','scene-id','remaining','duration','bound','updated']) $(id).textContent=''; }
function render() {
    const scene = sessions.find(s => s.session_id === $('sessions').value);
    $('scene').hidden = !scene; $('empty').hidden=Boolean(scene);
    if(!scene) return;
    const terminal = ['ENDED','EXPIRED'].includes(scene.state);
    $('state').textContent=stateLabel(scene);
    $('remaining').textContent=scene.state==='RUNNING' ? `剩余 ${Math.ceil(scene.remaining_s / 60)} 分钟` : '';
    $('scene-device').textContent=scene.device_id; $('scene-id').textContent=scene.session_id;
    $('duration').textContent=scene.duration_s == null ? '尚未设置' : `${scene.duration_s / 60} 分钟`;
    $('bound').textContent=scene.examiner_bound ? '已确认' : '待管理员确认';
    $('bind-form').hidden=me.role!=='admin' || scene.state!=='PENDING_BIND' || scene.examiner_bound;
    options('examiner',examiners.filter(e=>e.devices.includes(scene.device_id)).map(e=>[e.principal_id,e.principal_id]));
    $('configure-form').hidden=me.role!=='examiner' || !scene.examiner_bound || !['PENDING_BIND','READY'].includes(scene.state);
    $('start').hidden=me.role!=='examiner' || scene.state!=='READY' || !scene.duration_s;
    $('end').textContent=['PENDING_BIND','READY'].includes(scene.state) ? '取消场次' : '提前结束';
    $('end').hidden=me.role!=='examiner' || terminal;
    $('void').hidden=me.role!=='admin' || terminal;
}
async function refresh() {
    me=await client.request('/me'); $('admin-create').hidden=!me.can_create;
    const data=await client.request('/sessions'); const selected=$('sessions').value; sessions=data.sessions;
    options('sessions',sessions.map(s=>[s.session_id,`${s.device_id} · ${stateLabel(s)} · ${s.session_id.slice(0,8)}`]));
    if(sessions.some(s=>s.session_id===selected)) $('sessions').value=selected;
    render(); $('updated').textContent='服务器状态更新于 '+new Date().toLocaleTimeString('zh-CN');
}
async function run(task) { if(busy) return; lock(true); try {await task();} catch(e) {message(errors[e.message] || '暂时无法获取服务器结果，请稍后重试。');} finally {lock(false);} }
async function submit(op) {
    pending=op;
    try {
        const result=await client.request(op.path,op.body,op.key);
        pending=undefined; $('retry').hidden=true;
        message(result.replayed ? '已核对同一操作，未重复执行。' : '操作已完成。');
        await refresh();
        if(result.session) { $('sessions').value=result.session.session_id; render(); }
    } catch(e) {
        if(e.definite) {pending=undefined; $('retry').hidden=true;}
        else if(pending) {$('retry').hidden=false; message('尚不能确认操作结果。请重试同一操作，服务器会防止重复执行。'); return;}
        throw e;
    }
}
$('login-form').addEventListener('submit',event=>{event.preventDefault();run(async()=>{
    client=new OperatorClient($('token').value); $('token').value='';
    try { me=await client.request('/me'); examiners=me.role==='admin' ? (await client.request('/examiners')).examiners : []; await refresh(); }
    catch(e) {reset();throw e;}
    $('identity').textContent=`${me.principal_id} · ${me.role==='admin'?'管理员':'考官'}`;
    options('device',me.devices.map(d=>[d,d])); $('admin-create').hidden=!me.can_create; $('login').hidden=true; $('workspace').hidden=false;message('登录成功。');
});});
$('logout').onclick=()=>{reset();lock(false);message('已退出，令牌已从页面内存移除。');};
$('refresh').onclick=()=>run(refresh); $('sessions').onchange=render;
$('retry').onclick=()=>run(()=>submit(pending));
function form(id, action, body) {$(id).addEventListener('submit',event=>{event.preventDefault();const path=action ? `/sessions/${encodeURIComponent($('sessions').value)}/${action}` : '/sessions';run(()=>submit(operation(path,body())));});}
form('create-form','',()=>({device_id:$('device').value}));
form('bind-form','bind',()=>({examiner_id:$('examiner').value}));
form('configure-form','configure',()=>({duration_s:Number($('minutes').value)*60}));
for(const action of ['start','end','void']) $(action).onclick=()=>{if(action!=='start' && !confirm(action==='end'?'确认提前结束本场面试？':'确认作废本场？此操作不能恢复。'))return;run(()=>submit(operation(`/sessions/${encodeURIComponent($('sessions').value)}/${action}`,{})));};
setInterval(()=>{if(client && me && !busy && !pending && !document.hidden) run(refresh);},10000);
