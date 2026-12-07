export function noticeErrorMessage(data) {
    if(data?.detail?.code==='TEST_SEND_SCOPE_MISSING')return '认证成功，但应用未获得发送消息权限（im:message:send_as_bot），请在飞书后台开通并发布应用版本后重试。';
    if(data?.detail?.code!=='TEST_AUTHENTICATION_FAILED')return '请求未完成，请先查看已保存的发送状态。';
    if(data.detail.diagnostic?.error==='invalid_scope')return '应用身份权限范围不匹配，需要检查 scope 参数与已开通权限。';
    const code=data.detail.diagnostic?.code;
    const messages={
        20002:'应用凭据未通过校验，请核对同一应用的 App ID 和 App Secret。',
        20048:'飞书未找到该应用，需要检查 App ID。',
        20069:'应用未启用，需要检查发布和启用状态。',
        20063:'认证请求缺少参数，需要检查接入代码。',
        20140:'当前认证方式不受应用支持，需要检查应用认证配置。',
    };
    return messages[code] || (Number.isInteger(code)?`飞书认证未通过（错误代码 ${code}），需要检查接口响应。`:'飞书认证暂未完成，需要检查网络或接口响应。');
}
