# R1 面试助理源码基线

核查日期为 2026 年 12 月 5 日。下列结论是本地源码阅读证据，未表示机器人现场通过。

## 仓库版本

| 仓库 | 提交 | 接管时状态 |
| --- | --- | --- |
| phanthymotus | db4911c30d8f2cb288adcfd0192c1004f4a12542 | main，工作树干净 |
| phanthymotus-driver | ba327ed14271f8d69d2a8875bbf7e0517c37d89f | interview/r1-greet，有既有未提交改动 |
| unitree_sdk2 | b7fec6020eb93d4c059a6edf19905e12a75a8d3d | main，工作树干净 |
| unitree_sdk2_python | 814556d15970dd2ecf1c9984e845ca02ab07e206 | master，工作树干净 |

## Core 源码证据

以下路径相对 phanthymotus，行号对应上表基线提交。

| 位置 | 已核实结论 | 开发影响 |
| --- | --- | --- |
| agent-core/src/event/skills.py:47 | 从 config.skills.installed 读取技能；可见性和运行时激活分开 | 交付 Motus Skill 定义，不能把 Codex 的 SKILL.md 当成平台安装格式 |
| agent-core/src/scheduler.py:89 | add_once 用 asyncio 唤醒并投递文本事件，支持同步 on_fired | 尚未核实固定受信回调及现场播报路由；不能仅靠文字事件保证业务迁移 |
| agent-core/src/schedules.py:170 | register 复用 task_store，超过 600 秒宽限期的旧提醒不再补发 | 面试到期必须独立收敛状态，不能套用通用提醒的丢弃策略 |
| agent-core/src/task_store.py:36 | 任务以 JSON 保存至 SQLite；load_all 清除非活跃任务 | 不适合作为完整面试审计的唯一记录，新增专用会话表 |
| agent-core/src/channel/manager.py:822 | send_to_channel 主要处理原始会话上下文及受信机器人路由 | 尚未形成限定到本场考官的服务契约 |
| agent-core/src/channel/adapters/feishu.py:454 | _send_raw 固定 receive_id_type=chat_id，返回类型为 None | 需核实真人私聊路由，并保留平台受理结果及 message_id；chat_id 本身不能证明该链路不可用 |

## R1 Driver 源码证据

Driver 当前工作树 `unitree/r1/driver.yaml:18`、`:19`、`:32` 分别声明 mic、tts、asr；`:20` 的 greet 属于接管前未提交工作。这里只确认声明存在，未运行设备能力。

保留的既有修改：`unitree/r1/config.yaml`、`device.py`、`driver.yaml`、`main.py`。保留的未跟踪文件：`unitree/r1/tests/README-greet.md`、`test_greet.py`。

## 环境与集成缺口

现场设备型号细分、驱动镜像、固件、Scheduler 实际数据位置、飞书应用权限、测试租户与账号均待现场核对。未读取或复制部署密钥值。尚未修改 Core 启动流程、注册新工具、操作画布或向飞书发送真实消息。
