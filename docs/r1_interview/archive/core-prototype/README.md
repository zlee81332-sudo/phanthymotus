# Core 原型历史记录（已归档）

这些文档描述 2026 年 12 月 7 日纠偏前的 Core 修改、离线测试和独立真人测试，不是当前 Skill 的部署或验收说明。其中 agent-core/src/interview_* 等路径只存在于备份分支，不能按旧路径在当前分支启动。

完整代码和测试保留在 [archive/r1-core-prototype-20261207](https://github.com/zlee81332-sudo/phanthymotus/tree/archive/r1-core-prototype-20261207)，备份提交为 d54de145235360c6468bd9778011f4d057e71f3a。

如需复查，使用独立 worktree：

```sh
git worktree add /path/to/separate-review archive/r1-core-prototype-20261207
```

不要将旧配置、管理网页、SDK 测试入口或数据库安装脚本作为正式 Skill 部署步骤。当前入口见 ../../PROGRESS.md 和 ../../DELIVERY_AUDIT.md。数据库、飞书绑定及真实收件证据没有被删除，开发原目录与运行中的容器未修改。
