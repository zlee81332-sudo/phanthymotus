> 历史Core原型材料，已于2026年12月7日归档；不是当前Skill的部署或完成状态。当前入口见 [进度](../../PROGRESS.md)。

# 飞书定向私聊通知（第一阶段）

已实现考生 HELP / REVIEW 通知队列到飞书私聊的源码接入，默认关闭。复用现有 Channel 的应用凭据、令牌缓存和生命周期，不新建第二个飞书连接。当前证据为模拟 HTTP、真实临时 SQLite 和后台消费者测试；没有读取真实应用密钥、启动现场实例或向真人发送消息。

## 路径与范围

```text
考生受限工具 → SQLite 通知队列
    → NotificationWorker 领取租约
    → 发送前检查场次，提交发送标记
    → 按可信 tenant_id + app_id 查找配置的 Channel
    → 现有 FeishuAdapter.send_interview_notice
    → 飞书 open_id 私聊 API
    → 保存 message_id 或失败/未知状态
```

通知正文由服务器固定模板生成，包含求助/验收类型、助理设备、场次短编号、UTC 请求时间和发送准备时的剩余秒数。它不包含考生原话、模型自由文本、成绩或简历。接收人取场次绑定的 examiner_ref，该值在真实飞书部署必须是该应用下的 open_id；不能填群 chat_id、邮箱、操作人员 principal_id 或其他应用的 open_id。候选人和模型不能指定收件人或通道。

本页描述第一阶段通知发送。后续已增加授权考官自助管理，以及默认关闭的 [飞书私聊绑定与管理指令](FEISHU_COMMANDS.md)，从 SDK 长连接专用钩子识别可信身份；通用 Channel 聊天及其自动注册不授予面试管理权限。交互卡片、已读回执和评分仍未实现。

## 发送结果与去重

- 使用 `POST /open-apis/im/v1/messages?receive_id_type=open_id`，msg_type=text，uuid 取持久的 notification_id（32位十六进制），同一通知的已知拒绝重试沿用该值。
- 只有 HTTP 2xx、整型 code=0 且返回有效 om_ 消息编号时记录 SENT；表示飞书 API 接受，不表示考官已读。
- 明确的限流、令牌失效拒绝可退避重试；令牌失效会让缓存过期，下一次尝试获取新令牌。重试最多 3 次发送尝试，默认退避 5、10 秒，并取飞书数字秒数的 Retry-After / x-ogw-ratelimit-reset 与本地退避的较大值。
- 已知的权限不足、收件人不可用等拒绝直接 FAILED。缺少映射、运行中通道被换成其他应用或平台时同样不会改投其他收件人。
- 通道未启动、令牌获取失败等确定发生在消息 POST 之前的情况按可重试处理，同样受尝试次数限制；长期不可用最终 FAILED，需要工作人员排查。
- 超时、连接中断、5xx、重定向、未知错误码、缺少消息编号及“消息正在发送”（230049）均不假定未发送，记录 UNKNOWN，不自动重发。官方 UUID 去重窗口有限，不替代持久状态判断。
- 队列消费者单实例逐条发送；SQLite 租约也保护多消费者竞争。崩溃前未标记发送的过期租约可以重新领取，已标记发送的过期租约收敛到 UNKNOWN。

收到取消信号时，已经开始发送的通知先持久记录 UNKNOWN，再完成正常停止。数据库事务在线程中运行；退出等待已提交的数据库工作完成。消息发送默认总超时20秒，必须小于租约30秒并保留至少1秒余量。

到期或提前结束会取消 QUEUED 和未进入发送阶段的请求。已进入发送阶段的请求可能晚到，不能保证撤回；令牌等待期间通道停止或应用身份变化会在消息 POST 前再次拒绝。重启后的原队列可以继续处理，UNKNOWN 不会自动重放。

## 配置与开关

[配置示例](feishu-config.example.json)为 Core config 的 `interview_feishu` 键：

```json
{
  "enabled": false,
  "poll_interval_s": 1,
  "send_timeout_s": 20,
  "routes": [
    {"tenant_id": "可信租户标识", "app_id": "已有飞书应用ID", "channel_id": "已有通道ID"}
  ]
}
```

配置中没有 app_secret 或 tenant_access_token，凭据仍由现有 Channel 受管配置提供。routes 必须匹配已启用的 feishu 通道和 app_id；仅支持 https://open.feishu.cn，每个通道仅映射一个租户/应用范围。应用与租户的对应关系由部署人员确认；本阶段不声称调用了飞书接口验证这个配置关系。

启用发送还要求 interview_management 或 interview 至少一项启用，并使用共同面试数据库。Core 在 Channel 已启动、生命周期恢复完成后启动消费者；退出时先停止考生输入，再停止通知消费者，最后关闭 Channel。没有配置或 enabled=false 时不创建消费者，不触发任何飞书发送。示例没有应用到本地或现场配置。

飞书应用需具有机器人能力和发送权限（如 im:message:send_as_bot），目标考官需在应用可用范围内。现有 Channel SDK 的安装、发布和长连接配置沿用项目流程。凭据不能放进仓库、URL、示例或聊天；运行日志仅记录异常类型，不记录供应商错误原文、消息文本或凭据。专用发送及专用令牌获取禁止跟随 HTTP 重定向，沿用现有环境代理与 TLS 校验。

## 测试与演示

使用 [测试依赖](management-test-requirements.txt)中的 aiohttp 3.13.5，仅补充到独立测试环境，生产项目原本已声明 aiohttp 依赖。

```sh
.venv-interview-tests/bin/python -m pip install -r docs/r1_interview/management-test-requirements.txt
.venv-interview-tests/bin/python -W error::ResourceWarning -m unittest discover -s agent-core/tests -p 'test_interview_*.py' -q
.venv-interview-tests/bin/python agent-core/tools/demo_interview_feishu.py
```

新增27项测试：固定 open_id 私聊、UUID、消息回执、令牌缓存和禁止重定向、平台/应用/租户范围、通道变更、明确拒绝、退避下限、超时与未知结果、重启恢复、取消、数据库故障重试和退出处理。传输测试拦截 aiohttp.ClientSession，现有 FeishuAdapter 的相关方法用 AST 隔离执行以避免包初始化和生产配置副作用；后台测试使用真实临时数据库与模拟通道，没有运行完整 SDK 或 Core。

完整 Python3.14 / 3.10 各225项，前端12项。缺少 aiohttp 时12项传输及实际类检查明确跳过，不计为通过；完整测试需安装上述依赖。演示模拟一次限流后同键重试成功，再模拟一次验收发送超时，验证 UNKNOWN 不重发。没有真实消息或真实身份验证证据。

## 官方接口依据

核对日期：2026年12月7日。

- [发送消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create?lang=en-US)：open_id、发送权限、uuid 去重窗口、回执与错误分类。
- [通用错误码](https://open.feishu.cn/document/server-docs/api-call-guide/generic-error-code)：令牌与接口限流。
- [消息常见问题](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/guide/faq)：消息频控。

## 下一阶段

从现有受信 SDK 长连接回调提取完整事件身份，增加一次性场次绑定及确定的管理指令；接入前核对租户、应用、操作者和重复事件，确保不通过共享 Agent 猜测管理权限。之后使用指定测试应用和账号进行真人收件验收，不需要 R1；机器人播报另行接入。

补充隔离集成检查（已纳入上述27项测试）：使用实际 FeishuAdapter 与 ChannelManager 的新方法、真实临时 SQLite 和模拟 HTTP，完成队列至消息回执，未启动 SDK 长连接或 ROS。既有飞书代理测试6项通过，1项 SDK 实物接口检查因独立环境未安装 lark_oapi 明确跳过；该检查不计为通过。

实际类联查命令：`.venv-interview-tests/bin/python agent-core/tools/check_interview_feishu_channel.py`。该检查修正并覆盖了适配器运行状态属性的兼容问题，不仅使用模拟类。

已新增独立的[本人绑定测试入口](LIVE_BINDING_TEST.md)，用于当前用户的测试应用；真实身份验收尚未完成。该入口没有替换生产Channel入站认证，也未增加飞书管理指令。

已新增[本人单次通知测试](SELF_NOTICE_TEST.md)。首轮真实尝试未成功，认证错误21001且无令牌；没有将模拟通过或绑定成功记为真人通知成功。
