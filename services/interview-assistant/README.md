# 独立面试场次工具服务 0.1

这是标准Skill的配套服务原型，不是Core补丁，也不会仅随Skill JSON安装而自动运行。场次/通知/名册/内部管理/到期扫描从已验证原型迁移，来源及变更见 [MIGRATION.md](MIGRATION.md)。本阶段增加固定设备工具与短时输入凭据，通过平台现有HTTP MCP协议提供候选人操作。

**已新增默认关闭的ROS输入适配器，并通过本机隔离ROS链路验证；尚未与真实R1、考官管理事件、飞书发送或到期TTS联调。** 公共工具默认拒绝通知，没有公开凭据签发或管理HTTP端点。只能核查协议和运行离线演示，不能直接用于正式面试。源码核查与待完成边界见 [INTEGRATION.md](INTEGRATION.md)。

## 测试和离线演示

使用已有隔离测试环境，不启动真实Core，不读取生产配置：

```sh
/path/to/python -W error::ResourceWarning -m unittest discover -s services/interview-assistant/tests -p 'test_*.py' -q
PYTHONPATH=services/interview-assistant/src /path/to/python services/interview-assistant/demo.py
```

演示使用合成身份、假时钟、临时数据库和模拟收件；不能算真人身份与收件验证。

## 仅查看工具发现协议

可以用独立私有目录启动loopback服务，默认不具备有效输入和真实发送能力：

```sh
PYTHONPATH=services/interview-assistant/src /path/to/python -m r1_interview.server \
  --state-dir /path/to/private/interview-state \
  --device-id assistant-r1-b --tenant-id REPLACE_OWNER_TENANT \
  --app-id REPLACE_APP --source-id REPLACE_TRUSTED_ASR_SOURCE
```

端点为 `http://127.0.0.1:18682/mcp`。服务公开 `interview_session` 一个工具，action为info/status/notify/notification_status；不会公开任意收件人、数据库路径或管理操作。source-id只是受管固定配置，不会自动认证网络上声称同名的来源；真实输入适配器仍待开发。

平台实际ping与Schema转换函数会用于测试此端点，但本轮不在用户画布注册服务，也不自动连接卡片。需要人工确认部署网络可达性、独立进程权限和注册范围后才能正式接入。

## 输入与数据边界

- 真实输入适配器核验来源后，才能在内部调用TurnAuthority.issue(VerifiedInput)。此入口不向模型、MCP或HTTP暴露，当前测试以合成适配器代替。
- 凭据绑定固定来源、事件摘要、场次及版本，最长90秒。重复事件不会延长有效期或被绑定到下一场；服务重启后旧签名失效，必须获取新输入。
- trace_id、instance_id仅作平台元数据，不授予身份或选择设备。模型不能指定场次、考官或消息正文。
- 同一输入只允许选择HELP或REVIEW一种通知，相同请求去重。通知仍由服务端读取场次固定考官；只有离线测试显式允许排队，反馈会注明没有真实发送。
- SQLite保存场次、事件事实、名册、通知状态及输入摘要，不保存语音原文或完整输入凭据。默认命令行目录0700、库0600；备份、清理和保留期限仍需部署前明确。
- 凭据机制不等于Core全局权限隔离。部署前必须保证模型执行环境不能读写本服务数据库、管理员凭据或签名内存；这不能只靠requiredTools声明。

考官管理、消息发送和到期播报将按接入核查逐步补齐，不开放模型直接管理数据库，不再次修改Core。

## ASR输入适配进展

详见 [ASR输入说明](ASR_INPUT.md) 与 [默认关闭配置](asr-input.example.json)。接收组件验证每条消息的对应发布者GID和DDS源时间，保留索引去重与固定场次短时凭据；通过现有认证事件接口交给Core，不修改Core。

Jazzy的rclpy未暴露逐消息GID，本服务为此提供独立rclcpp接收程序，走私有父子进程管道；构建、Python ABI边界、本机ROS验证与暂未解决的部署信任条件都在ASR_INPUT.md中记录。新组件不会随Skill JSON自动安装，也没有在当前画布启用。
