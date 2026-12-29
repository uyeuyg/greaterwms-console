"""core：横切能力（状态迁移审计），不承载业务流程。

与 domain/ 的分工：
- domain/ 决定"能不能变、变成什么"（纯逻辑，可单测）
- core/ 负责"把这次变化记下来"（持久化，需数据库）
"""

default_app_config = "core.apps.CoreConfig"
