> 历史Core原型材料，已于2026年12月7日归档；不是当前Skill的部署或完成状态。当前入口见 [进度](../../PROGRESS.md)。

# R1 面试助理可信管理接口

新增 `/api/interview-management` HTTP API，默认关闭。开启 examiner_self_service 后，已授权并在持久名册完成飞书绑定的考官可自建自管；管理员仍可创建场次、从服务端名单确认绑定和作废。接口不属于考生工具集合，也没有注册为 MCP 工具。

兼容原有“后台可信名单加管理员确认”入口；自助模式额外检查已由可信飞书事件写入的持久名册。网页登录仍使用独立操作令牌，不是飞书 OAuth 登录；尚未现场部署。

## 身份与作用范围

每位操作人员使用独立随机令牌，配置只保存 SHA-256 摘要。身份、角色、租户、应用、考官标识和允许管理的助理设备全部来自服务端配置，不接受请求正文里的身份声明。管理员绑定时选择配置中的 examiner_id，不接受任意 open_id、群 ID 或 URL。

管理接口独立验证 Authorization Bearer，不从 URL、Cookie 或请求正文读取令牌。Core 的共享 Dashboard 令牌不能代替考官身份；配置也会拒绝将其复用为操作人员令牌。普通后台仍受原 ACCESS_TOKEN 策略控制，正式部署需保护这些通用 API；管理令牌不扩大其权限。即使原 Dashboard 认证关闭，管理接口仍会自行校验操作人员身份。

管理员和考官都限定到配置的租户、应用及设备。考官还必须与本场已绑定身份相符。管理员不冒充考官开始考试，但可按授权作废场次。名单需由部署人员事先核对；令牌发放、撤销与配置更新目前通过受管配置及服务重载完成，不是在线账号系统。

## 考官自助与名册衔接（2026 年 12 月 7 日）

将 `interview_management.examiner_self_service` 设为 `true`，同时配置经审核的 examiner 操作人员和独立令牌。默认值为 `false`，兼容原有管理方式。自助模式下，管理服务在 `db_path` 同一个 SQLite 文件内初始化名册表；预绑定工具的 `--roster-db` 必须指向这个文件。部署目录和数据库应分别为 0700、0600；不要直接使用公开演示凭据。

名册工具负责验证飞书身份，部署人员负责授予管理权限：配置中的 `app_id`、`examiner_ref` 必须对应名册的应用 ID、open_id，并限定设备和应用所属租户。仅完成名册绑定不会自动获得管理令牌。已有独立名册库不会自动合并，已有本人测试绑定也不会自动导入；启用前应在选定共享库重新绑定或另行执行经过核验的数据迁移。

考官 POST /sessions 只提交 device_id，系统在同一事务内校验有效名册、创建场次、绑定本人、记录 BOUND 事件及幂等凭据。请求中不能选择他人或更改收件人。管理员在自助模式下为场次绑定考官时也必须检查目标名册有效性。设时、开始和重复提交均重新检查有效名册；撤销与操作使用同库写事务串行，避免读完授权后绕过撤销。

外部考官的 sender_tenant 属于本人企业，不能作为机器人应用租户。场次租户及应用始终取可信操作人员配置，收件人固定为其应用下已登记的 open_id。跨应用名册记录不授予权限。

撤销后禁止自建、设时、开始及其重放，仍允许查看、结束或取消自己的场次，管理员可作废。未开始场次取消记为 VOIDED，运行中提前结束记为 ENDED，原定到期仍优先。名册撤销不会改写现有场次收件人，也不自动撤回在途通知；需要停止本场时应结束或作废，以取消尚未发送的通知。

管理网页按 /me 的 can_create 显示创建入口，每次刷新重新检查。默认关闭的飞书私聊管理指令和生产 Channel 专用入站钩子已接入源码，详见 [飞书私聊管理](FEISHU_COMMANDS.md)；真人及完整实例仍待联调。

新增 10 项测试覆盖自建至结束、外部租户区分、撤销与重放、固定本人及越权、同键并发、绑定失败整场回滚、同设备占用、取消与重绑、默认关闭、HTTP 身份注入。两套 Python 全套各 283 项通过；3 项管理客户端单元测试和 Chromium 管理流程检查通过，含自建、自动绑定、取消和手机布局。均使用合成数据。

## 接口

所有路径均相对 `/api/interview-management`。写操作必须提供 Idempotency-Key，开始、结束和作废的正文为 `{}`。

| 方法和路径 | 权限 | 正文或用途 |
| --- | --- | --- |
| GET /me | 当前操作人员 | 返回自己的配置标识、角色、设备范围及 can_create |
| GET /examiners | 管理员 | 列出同范围的配置考官，不返回供应商用户标识 |
| GET /sessions | 管理员或绑定考官 | 最多返回100条有权查看的场次 |
| GET /sessions/{id} | 管理员或绑定考官 | 查询本场当前状态和剩余时间 |
| POST /sessions | 管理员或启用自助且名册有效的考官 | device_id；考官建场自动绑定本人 |
| POST /sessions/{id}/bind | 管理员 | examiner_id，管理员确认可信名单身份 |
| POST /sessions/{id}/configure | 绑定考官 | duration_s，严格整数，禁止布尔值或字符串 |
| POST /sessions/{id}/start | 绑定考官 | 开始计时 |
| POST /sessions/{id}/end | 绑定考官 | 提前结束；自助模式也可取消未开始的本人场次 |
| POST /sessions/{id}/void | 管理员 | 授权作废待绑定、已准备或运行中的场次 |

读写结果隐藏真实考官标识、应用凭据和供应商诊断内容。请求正文不允许额外字段。未认证返回401，越权403，不存在404，参数错误422，状态或请求键冲突409。

## 去重、审计与事务

请求键在每位操作人员范围内唯一。同键、同动作和同参数会复用操作凭据；同键换动作、场次或参数返回 REQUEST_ID_CONFLICT，不执行新操作。身份及权限重新校验后才允许重放。更改请求参数或修正一个已记录的失败操作，应使用新的请求键。

操作改变、生命周期事件、尚未发送通知的取消，以及请求凭据在同一数据库事务提交。提交前崩溃会一起回滚；重复开始不会重置截止时间。到期优先于提前结束。成功响应包含 replayed、当时的 applied_version 和场次的当前状态，因此重试旧开始请求时，不会将已经结束的场次显示为仍在运行。

`interview_management_requests` 记录通过权限校验后的操作尝试，包括配置操作人、请求键、动作、场次、结果分类、版本和时间。失败身份验证和越权请求不写入此表；它不是完整的安全事件日志。表中没有令牌、完整请求正文、录音或面试作答。请求键应使用独立操作 ID，不复用任何凭据。

## 配置与数据库

[配置示例](management-config.example.json)属于 Core config 的 `interview_management` 键，默认 enabled=false，未应用到本地或现场配置。示例中的摘要和身份均为占位内容，启用前必须替换。

管理与考生运行时都启用时，必须指向同一个面试数据库，启动代码会校验。原有 Core 配置库和 Driver 未改动。会话新增 app_id，在创建时固定应用范围；旧的已绑定记录会从 examiner_app_id 补齐。旧的未绑定且没有应用信息的记录不能直接用管理 API 接管，需要管理员先核对并迁移或清理。迁移目前只验证临时数据库，未操作现场数据。

管理 API 改变场次事实，考生运行时使用固定的 topic/device_id/tenant_id/app_id 自动读取该设备最新场次。空库启动、新建、换场及重启不依赖内存回调；模型等待或排队中的旧输入会失效。结束后可查询本场终态，新建后自动切到新场。旧的显式 session_id 配置仅保持原行为。详见 RUNTIME_INTEGRATION.md。

## 验证与演示

测试依赖与 Core 运行依赖分开，在独立虚拟环境安装，版本见 [测试依赖](management-test-requirements.txt)。

```sh
python3 -m venv .venv-interview-tests
.venv-interview-tests/bin/python -m pip install -r docs/r1_interview/management-test-requirements.txt
.venv-interview-tests/bin/python -W error::ResourceWarning -m unittest discover -s agent-core/tests -p 'test_interview_*.py' -q
.venv-interview-tests/bin/python agent-core/tools/demo_interview_management.py
```

本机实际测试环境为 `/home/lz/r1_interview/.venvs/interview-tests`。共198项测试通过，其中新增23项管理逻辑测试和18项实际 FastAPI 请求测试。后者运行了挂载 API 和现有 auth_middleware，验证共享令牌隔离、匿名拒绝、请求身份注入、跨场次访问、去重、正文约束和路径边界；没有启动完整 Core、ROS 或真实机器人。

另建 Python3.10 隔离环境 `/home/lz/r1_interview/.venvs/interview-tests-py310`，使用项目声明的最低 FastAPI 0.135.3、Pydantic 2.14.4、Starlette 1.7.0、httpx 0.28.1，198项也全部通过，包括18项 HTTP。Python3.14环境使用 FastAPI 0.165.1、Starlette 1.10.0、httpx 0.29.0。测试依赖文件按 Python 版本选择已验证组合；语法检查也通过。完整 Core 启动及真机验证仍未进行。

演示使用进程内真实 HTTP 请求、合成操作人员、临时随机令牌、假时钟和临时数据库，展示创建、绑定、设时、开始、重试和提前结束。令牌不会输出，也不向任何真人发送消息。


## 管理网页与本地预览

Core 静态入口为 `/interview-management.html`。自助模式下，名册有效的授权考官登录后可创建自动绑定本人的场次、设置分钟数、开始、结束或取消；管理员保留建场与受信名单绑定入口。管理员可作废场次。页面按服务器状态显示按钮，权限最终仍由 API 校验。每 10 秒刷新一次服务器状态；剩余时间为最近一次服务器快照，页面显示更新时间。

使用独立操作令牌，不使用 Dashboard 令牌。令牌只留在内存，不进入 URL、cookie、localStorage 或 sessionStorage；刷新和退出后清理。网络结果不确定时保留原参数与 Idempotency-Key，锁定其他操作并允许重试同一操作；明确拒绝后可修正操作。开始的响应丢失时重试不会重置截止时间。页面仅使用同源 API，不加载第三方资源。

可以使用临时数据库独立预览，不需要启动完整 Core、ROS 或模型：

```sh
# 在上述独立测试环境另外安装本地预览依赖（本机验证 uvicorn 0.55.0 / Python 3.14）。
.venv-interview-tests/bin/python -m pip install uvicorn==0.55.0
.venv-interview-tests/bin/python agent-core/tools/demo_interview_management_web.py
# 浏览器打开 http://127.0.0.1:18679/interview-management.html
```

演示固定监听本机回环地址，使用脚本 DEMO_TOKENS 中明确标记的公开合成凭据；不读取 landing、生产配置或真实场次，退出时删除临时数据库。这些凭据不能用于部署。该预览未接入 DDS、模型和通知发送。

浏览器检查需要 Playwright 与 Chromium：先启动上面的临时服务，再运行 `node agent-core/tools/check_interview_management_web.cjs`。如果 Playwright 安装在共享运行时，可设置 NODE_PATH。检查覆盖建场→绑定→设时→开始→响应丢失与同键重试→提前结束→新场→作废，以及 390px 手机无横向溢出、登录刷新/退出清理和脚本错误。另有 3 项客户端单元测试：`node --test agent-core/web/js/interview-management-client.test.mjs`。这些验证不替代真实 Core 和机器人联调。

本次浏览器合成数据截图：[桌面](screenshots/management-desktop.png)、[手机](screenshots/management-mobile.png)。

自动到期与重启恢复已接入 Core 生命周期，启用任一面试服务后跟随启动；默认每秒扫描，到期不依赖页面或模型请求。启动先补齐停机期间的到期状态，未到期场次沿用原截止时间。详见 [生命周期说明](LIFECYCLE.md)。本地独立网页演示服务仍仅演示管理 API，未装载 Core 后台扫描。

飞书通知发送已可选接入，复用管理员确认的本场考官 open_id；配置、发送状态与真实联调边界见 [飞书通知说明](FEISHU.md)。这不等于已实现飞书登录。
