# R1 实操面试助理：标准 Skill 草稿

正式交付对象是 [skill.json](skill.json)，不是 Core 补丁。它使用平台现有字段声明触发说明、执行指令和工具依赖，不携带新后台服务，不要求修改 Core、Driver、数据库或构建镜像。

当前为能力核查与对话验证草稿，**不能完成可信计时和自动考官联络的完整闭环**。不能据此提交完成验收或榜单审核。完整需求没有被删减，能力缺口列在 [交付核查](../../docs/r1_interview/DELIVERY_AUDIT.md)。

## 按 landing 使用

1. 在技能广场使用自己的账号，在“我的技能”创建草稿。依据 skill.json 填写名称、简介、指令和工具依赖。已有平台支持本地导入，但正常交付优先“我的技能”，本项目不提供直接修改 data.db 的安装脚本。
2. 由开发者本人理解并手动连接必要卡片。当前候选依赖为 asr、tts、channel_request、channel_reply、独立服务的 interview_session，以及决策核心；工具名称、前缀和配置以实际机器人为准。声明 requiredTools 不会自动安装或连线，也不会授予权限。
3. 先验证意图识别、澄清和缺少服务时的真实反馈。可信场次、身份关联和通知入口未验证前，不进入正式面试，不用普通聊天记忆或“我是考官”补齐授权。
4. 后续确认需要脚本时，先检查标准随附文件的创建、安装与取用路径；脚本不能仅因被 Bash 调用，就被视为具有可信身份边界。确认必须新增通用卡片时，才进入对应 Driver/Perception 仓库开发与验收。此 Skill 不要求先给每个 Python 模块造卡片。
5. 接通完整能力并完成双机器人真机测试后，带 Master、老师验收，再提交技能审核。发布后用技能广场已发布截图登记榜单。编辑技能后按 landing 要求卸载并重新安装验证；此文档不自动执行这些操作。

## 本机格式验证

使用现有隔离测试环境：

```sh
/home/lz/r1_interview/.venvs/interview-tests/bin/python skills/r1-interview-assistant/verify_delivery.py
```

验证器直接读取未修改平台的验证、导入、列表与激活函数，在内存配置和 FastAPI TestClient 中执行；同时检查 Core 相对 origin/main 没有差异。它不登录、不改数据库、不连接设备，不是机器人运行或审核通过的证明。验证器不是 Skill 的运行时依赖。

## 原型回查

此前的计时、飞书、受限模型网关及303项测试保留在 [原型备份分支](https://github.com/zlee81332-sudo/phanthymotus/tree/archive/r1-core-prototype-20261207)。其中6个纯业务模块已迁移到独立服务，当前不依赖备份分支的Core补丁。独立服务迁移后的测试重新运行，不能把历史原型测试计入当前标准Skill的验收结果。

默认关闭的ROS输入适配器和本机链路验证现已提供，见 [输入适配说明](../../services/interview-assistant/ASR_INPUT.md)。草稿0.5.0说明了recognized_text与短时凭据的处理方式；真实R1样本、权限隔离与完整现场流程仍未验证。
