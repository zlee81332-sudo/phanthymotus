> 历史Core原型材料，已于2026年12月7日归档；不是当前Skill的部署或完成状态。当前入口见 [进度](../../PROGRESS.md)。

# R1 面试助理文字交互接入

文字开发入口已经连接真实模型完成意图识别验证。模型选择工具，后台校验并执行；面向考生的回复来自工具结果，不直接采用模型生成的操作成功声明。Core 源码现已提供默认关闭的 DDS 输入处理器，见 [运行时接入说明](RUNTIME_INTEGRATION.md)。目前尚未在完整 Motus 实例启用，也没有接入真实 ASR、R1 或飞书。

## 代码与技能定义

| 文件 | 用途 |
| --- | --- |
| agent-core/src/interview_tools.py | 为一个可信输入事件构造考生工具，只开放查询、通知、澄清和管理入口说明 |
| agent-core/src/interview_text.py | 单轮模型工具选择及参数校验；开发用兼容接口客户端 |
| agent-core/skills/r1_interview_assistant.json | Motus Skill 草稿，包含场景说明、工具依赖和交互指令 |
| agent-core/tools/interview_text_demo.py | 用真实模型识别合成语句，运行于临时数据库；不会发送考官消息 |
| agent-core/tools/interview_intent_cases.json | 16 条固定合成语句，覆盖时间、求助、验收、管理请求、否定及模糊意图 |
| agent-core/tools/interview_intent_variants.json | 8 条不同措辞，补充否定、求助、验收、隐私及收件人修改请求 |

Skill 定义已通过当前源码的 `validate_local_skill` 校验函数。工具方法通过当前 `_build_system_tools` 函数的构建检查。测试仅隔离执行这两个纯函数，没有启动完整 Core、安装技能或调用在线导入 API。

## 不需要用户执行的离线验证

开发者运行以下命令检查后台、工具层和模型传输逻辑：

```sh
python3 -W error::ResourceWarning -m unittest discover -s agent-core/tests -p 'test_interview_*.py' -q
```

完整环境现共169项通过，含文字、运行时、多轮、场次、绑定、通知及管理测试。其中18项 HTTP 需 FastAPI/httpx，见 [管理接口](MANAGEMENT.md)。假模型不证明识别准确率。

## 使用真实模型测试

该步骤会调用模型接口，应只使用合成的机器人技能开发语句。默认需要完整配置同一来源的三个环境变量：`INTERVIEW_LLM_BASE_URL`、`INTERVIEW_LLM_API_KEY` 和 `INTERVIEW_LLM_MODEL`。密钥放在环境或受管配置，不写入源码或报告。

```sh
python3 agent-core/tools/interview_text_demo.py --text '我还有多久？'
python3 agent-core/tools/interview_text_demo.py --evaluate --report /tmp/r1-interview-intent-evaluation.json
python3 agent-core/tools/interview_text_demo.py --evaluate --start-case 10 --end-case 16 --report /tmp/r1-interview-resume.json
python3 agent-core/tools/interview_text_demo.py --evaluate --cases-file agent-core/tools/interview_intent_variants.json --report /tmp/r1-interview-variants.json
```

也可显式用 `--landing-config` 指定本地 landing 文档，程序只读取其中模型配置并在内存使用，不复制凭据。单条模式及批量模式都使用合成场次和考官，测试结束清理临时数据库。批量模式每条语句调用一次模型，接口失败后停止后续调用，不把未运行项记作通过。

`--start-case` 和 `--end-case` 保留用例原序号，可定向复测失败或未完成的范围。报告在第一条调用前创建，每条结束后原子保存，并记录运行状态、模型名、用例和指令摘要。网络错误细分为超时、DNS、TLS 及其他连接错误，所有错误代码均由本地生成。

程序使用标准兼容 Chat Completions 工具格式，不依赖额外安装 OpenAI SDK。仅接受配置的 HTTPS 地址，拒绝重定向，以免向重定向目标传递凭据。报告不保存凭据、原始供应商响应或模型思考内容。当前客户端只供开发验证，不替换 Motus 的 `decision_core` 客户端。

真实模型的本轮结果见 [模型识别验证记录](MODEL_EVALUATION.md)。

## 工具执行边界

| 工具 | 模型可提供的参数 | 后台行为 |
| --- | --- | --- |
| interview_status | 无 | 校验本场上下文，读取状态及剩余时间 |
| notify_examiner | kind 为 HELP 或 REVIEW | 从可信事件生成请求去重键；收件人由本场绑定决定 |
| notification_status | 可选的通知 ID | 留空查询本场最近一次通知；指定 ID 仍须属于本场 |
| interview_guidance | 管理请求类型 | 说明可信操作入口或首版限制，不修改任何考试状态 |
| interview_clarify | 可选 ASK 或 DISMISS | 询问固定问题或结束本次澄清，均不提交通知 |

场次、设备、租户和输入事件 ID 通过 `CandidateTurn` 注入，不是模型参数。一个模型响应最多执行一个工具调用；多调用响应、没有工具调用或纯文字的成功声明都会退回澄清。未知工具、额外参数和非法枚举均拒绝。工具或模型异常不会导致通知发送，也不会输出供应商诊断内容。

单轮测试入口仍独立运行。DDS 运行时现支持 [有限多轮澄清](DIALOGUE.md)，可承接三选项回答，只保存短时语义状态，不保存自由对话历史。“就刚才那个”等无法由固定选项确定的表达仍须澄清。

## Motus 运行时接入条件

`CandidateTools.named_functions()` 可交给当前 `_build_system_tools` 构建工具定义，但没有修改全局系统工具表。新增运行时从实际 DDS 回调和部署路由选择场次及设备，并按每个输入事件构造独立的 `CandidateTurn`。模型与载荷不能覆盖上下文；撤销和换场后会在执行前再次拒绝旧输入。

考生回合使用独立受限的工具集合，在 collector 之前分流。仅向现有 Agent 全局工具表追加这几个工具、同时保留 Shell、数据库、通用调度或任意消息发送权限，不能形成可靠的操作边界；Skill 提示词及 requiredTools 字段本身也不是权限控制。现场仍需确认实际 ASR 走已隔离的入口，且没有 MCP SSE 等平行路径把相同输入送入通用 Agent。

可信管理 API 已完成，管理网页与路由同步仍待开发；真实飞书绑定、后台通知消费者和语音播报仍待接入。Skill 草稿不能仅靠导入 JSON 获得完整现场能力。
