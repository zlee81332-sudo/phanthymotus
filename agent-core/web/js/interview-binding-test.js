const $=id=>document.getElementById(id);
let busy=false;
const labels={DISCONNECTED:'尚未连接',CONNECTING:'正在连接飞书',CONNECTED:'连接成功，可以继续配置飞书事件订阅',ERROR:'连接失败，请检查应用凭据和网络。',STOPPED:'连接已停止，请联系开发助手检查。'};
async function api(path,body){
    const response=await fetch('/api/'+path,{method:body===undefined?'GET':'POST',cache:'no-store',redirect:'error',headers:body===undefined?{}:{'Content-Type':'application/json'},...(body===undefined?{}:{body:JSON.stringify(body)})});
    if(!response.ok)throw new Error('请求失败，请联系开发助手检查。');return response.json();
}
async function refresh(){
    const state=await api('status');$('app-id').textContent=state.app_id;$('connection').textContent=labels[state.connection]||'状态未知';
    $('challenge').textContent=state.challenge||'口令已使用';$('challenge-status').textContent=state.expired&&!state.bound?'口令已过期，请联系开发助手重新开启测试。':'口令仅用于本次测试，请只在你本人和机器人的私聊里发送。';
    $('connect-button').disabled=busy||state.connection!=='DISCONNECTED';$('secret').disabled=state.connection!=='DISCONNECTED';
    $('renew').disabled=busy||Boolean(state.bound);
    $('confirm').disabled=busy||!state.identity_received||state.expired||Boolean(state.bound);
    $('identity').textContent=state.identity_received?`已收到匹配口令的飞书账号（标识末尾 ${state.identity_suffix}）。请确认这条消息由你本人发送。`:'等待收到你的私聊口令。';
    if(state.bound)$('bound').textContent=`绑定成功。测试场次：${state.bound.session_id}。尚未设置时长或开始面试。`;
}
$('connect').addEventListener('submit',async event=>{event.preventDefault();if(busy)return;busy=true;const secret=$('secret').value;$('secret').value='';$('connect-button').disabled=true;try{await api('connect',{secret});$('message').textContent='连接已启动，等待飞书确认。';}catch(error){$('message').textContent=error.message;}finally{busy=false;await refresh();}});
$('confirm').onclick=async()=>{if(busy)return;busy=true;$('confirm').disabled=true;try{await api('confirm',{});$('message').textContent='你已绑定为本场考官。';}catch(error){$('message').textContent=error.message;}finally{busy=false;await refresh();}};
refresh().catch(error=>{$('message').textContent=error.message;});
setInterval(()=>{if(!busy)refresh().catch(error=>{$('message').textContent=error.message;});},1500);

$('renew').onclick=async()=>{if(busy)return;busy=true;try{await api('renew',{});$('message').textContent='已生成新口令，旧口令失效。';}catch(error){$('message').textContent=error.message;}finally{busy=false;await refresh();}};

$('disconnect').onclick=async()=>{if(busy)return;busy=true;try{await api('disconnect',{});$('message').textContent='连接已停止，可以重新填写密钥。';}catch(error){$('message').textContent=error.message;}finally{busy=false;await refresh();}};
