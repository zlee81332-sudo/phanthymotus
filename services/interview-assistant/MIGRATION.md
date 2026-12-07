# 原型模块迁移记录

来源固定为 archive/r1-core-prototype-20261207（d54de145235360c6468bd9778011f4d057e71f3a）。

已迁移 session、notifications、examiner_roster、management、lifecycle、tools 六个模块，当前仅改为独立Python包内相对导入。它们不加载Core配置、网页、DDS、SDK或模型，也没有复制Core认证豁免和Channel拦截器。

随模块迁移对应 session、notifications、examiner_roster、management、lifecycle 测试；测试导入改为独立包路径，日志断言同步为包内logger名称。迁移后重新运行，不沿用原型303项作为本服务通过数量。

management 是内部受信任服务，不是公开MCP管理工具。后续管理接入必须认证后才能调用；低层 bind_verified/create_pending 不是鉴权入口。当前服务尚未接入真实考官事件、真实ASR或消息发送。
