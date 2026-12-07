# 独立ASR输入与Core事件桥

2026 年 12 月 7 日。默认关闭；没有改Core、Driver、用户画布或当前运行配置。

## 已实现的路径

```text
固定R1 ASR话题 std_msgs/String
  → 独立ROS接收组件（唯一配置发布者、对应消息的GID、DDS源时间）
  → 有界输入队列（最多32个在途样本）
  → 校验index/text/confidence、时效、流epoch、发布者与重复索引
  → 固定场次与版本的短时turn_token
  → 固定本机Core /api/event（Bearer、TLS校验、禁止重定向）
  → 原有Core事件队列/模型收到 recognized_text 与 turn_token
  → 调用独立MCP interview_session查询或申请通知
```

本轮已验证独立接收、签发、事件传输与MCP查时。最后的真实模型执行、R1声音、飞书管理/发送及到期播报仍未现场联调。Core接受事件不等于模型执行、语音播完或考官收到通知。

## R1与ROS兼容性核查

本地R1 Driver的 `_AsrNode` 从 rt/audio_msg 接收JSON，按index去重后原样转发到 `/{namespace}/asr/text`。本服务目前严格使用index（非负递增整数）、text（非空文本）、confidence（配置为0..1或0..100）三个字段，忽略JSON中自报的身份、设备、场次、时间、URL或token。实际R1原始样本及置信度范围尚未取得，不能将合成样本兼容视为真机兼容。

真实本机ROS2 Jazzy试验发现，Python回调元数据有DDS时间戳，却没有publisher_gid；[官方Jazzy实现](https://raw.githubusercontent.com/ros2/rclpy/jazzy/rclpy/src/rclpy/subscription.cpp)也可核对这一点。仅从话题查询得到节点名/GID，不能证明当前消息属于那个发布者，因此没有降级为“同名就信任”。

新增 `native/receiver.cpp` 使用rclcpp的MessageInfo取得当前消息的RMW publisher_gid/source_timestamp，与唯一话题端点的GID、节点名、命名空间及类型对应后，经本服务创建的私有父子进程管道传给Python。管道没有公开网络入口，不传Core密钥给子进程，也不输出原始ASR日志。仍保留严格的rclpy实现供具备完整元数据的环境使用；Jazzy应明确配置原生接收组件，不能使用缺字段的Python路径来宣称接通。

## 来源与时效的实际边界

- 来源固定为启动时的scope.source_id，消息正文不能更改；要求唯一配置发布者及 std_msgs/msg/String，出现多个写入者或GID不匹配即拒绝。
- source_timestamp来自对应消息的DDS元数据，拒绝超过30秒前或未来5秒以上的消息；排队后签发前、发往Core前再次检查。它衡量DDS发布时效，不证明说话人身份或麦克风实际录音时刻。
- 流epoch由部署人员在核验发布者/重启状态后配置，服务不能根据不可信数据自动换epoch。索引必须递增，重复、乱序及同epoch更换GID拒绝；R1索引是否回绕、驱动重启后的行为需实测。部分RMW的GID只在应用上下文中有稳定性保证，变化时应停下核验，不能静默放宽。
- 接收策略要求显式FastDDS loopback-only配置。节点名和GID匹配不是DDS签名认证；还必须确认同总线其他参与者、主机/网络与进程权限，防止模型执行环境写入该受保护总线或读写本服务数据库。不能仅靠配置开关或requiredTools宣称权限边界已成立。
- 目前info仍明确trusted_ingress_connected=false，并用asr_bridge_active、asr_subscription_active分别报告运行状态，避免将订阅线程启动误报为整个可信部署已通过。
- SQLite只保存来源、epoch、索引、发布者摘要、DDS发布时间及投递状态，不保存语音原文、语音内容摘要或完整输入凭据。Core原有事件/模型日志可能保存文本与短时凭据，其设置与保留策略必须在部署前核查；本轮没有修改Core日志。

## 失败、重启与退出

Core固定目标只允许本机 `/api/event`，生产配置要求HTTPS，校验证书及主机名。可指定经核验的CA文件，不支持ssl=False或跳过证书校验。Core访问令牌从指定0600普通文件读取，不从landing、浏览器、Core数据库或环境中自动寻找。配置文件也要求0600，拒绝符号链接、目录、超长和相对路径。不会把令牌放在URL、日志或消息正文中。

Core确认HTTP200且业务code为整数200后，接收状态记ACCEPTED；明确的验证/认证拒绝记REJECTED；连接、超时、5xx、重定向或回执异常记UNKNOWN。不会自动重发同一句话；原始文字不落本服务磁盘，重启后也不恢复播放旧输入。崩溃遗留RESERVED会收敛为UNKNOWN。业务通知还有独立持久去重，不能将一次事件接受当作通知送达。

退出先停止输入接收，再取消桥接任务；在途SQLite排空，可能已发出的事件记UNKNOWN，尚未处理的内存样本丢弃。异常不会把原始话语转交不受限的备用入口。

## 配置与构建（尚未应用）

[配置示例](asr-input.example.json)默认enabled=false。只有完成来源/隔离/日志核查后，才配置真实话题、epoch、置信度范围、Core令牌文件、CA与本机原生接收程序路径。启动时添加 `--input-config /absolute/private/asr-input.json`；未提供时完全不加载ROS、不读取这些凭据。启用后通过现有MCP info声明固定topic_in，不自动改变画布连线。

在与目标ROS运行时匹配的环境构建独立组件：

```sh
cmake -S services/interview-assistant/native -B /path/to/build \
  -DCMAKE_PREFIX_PATH=/opt/ros/jazzy -DPython3_EXECUTABLE=/usr/bin/python3
cmake --build /path/to/build --parallel 2
```

运行时使用已核验的 `RMW_IMPLEMENTATION=rmw_fastrtps_cpp` 和loopback-only DDS profile。本轮只使用本机已有ROS库编译到临时目录，没有安装系统组件或改变现有DDS环境。正式打包、目标架构及部署位置仍待现场确认，不把临时构建目录当成持久发布产物。

由开发者本人确认输入链路唯一：不得让原始ASR和带凭据的输入同时直接触发同一决策核心；按landing手动理解并连接必要卡片。本轮未在用户画布接线或启用服务。

## 可恢复的验证入口

普通服务测试：

```sh
/path/to/python -W error::ResourceWarning -m unittest discover \
  -s services/interview-assistant/tests -p 'test_*.py' -q
```

真实本机ROS接收验证（用ROS匹配的Python，本机为系统3.12）：

```sh
/usr/bin/python3 services/interview-assistant/tools/check_ros_input.py \
  /path/to/reviewed/dds-local.xml /path/to/build/interview_asr_receiver
```

该验证同时确认第二个发布者的样本被拒绝。完整本机隔离链路：

```sh
/path/to/test-python services/interview-assistant/tools/check_input_flow.py \
  /path/to/build/interview_asr_receiver /path/to/reviewed/dds-local.xml
```

两项ROS验证固定使用独立域212和随机话题，生成合成String，不连接机器人、真实Core或飞书。第二项实际经过ROS、原生接收、输入桥、带认证头的模拟Core HTTP及独立MCP查时，确认重复索引只投递一次；不使用真实模型，不是现场验收。

本轮服务回归：Python3.14与3.10各140项通过；新增27项。原生构建、隔离ROS发布者验证和完整输入链路验证另行通过，不并入单元测试数量。标准Skill格式与激活仍需按verify_delivery.py核查；这些验证不构成真机验收。
