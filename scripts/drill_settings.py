"""演练用 settings：把 Django 指到 `WMS_DRILL_DB` 指定的 PostgreSQL 库。

为什么需要这个文件（而不是在脚本里改 settings）：
`manage.py` 是**独立进程**，脚本里改的内存 settings 对它无效；
而且回滚演练踩过"在 setup 之后改 DATABASES 无效"的坑。
所以把"按环境变量选库"做成一个可导入的模块，子进程只需
`DJANGO_SETTINGS_MODULE=drill_settings` + `PYTHONPATH` 带上 scripts 目录。
"""

import importlib.util
import os
from pathlib import Path

_BASE = str(Path(__file__).resolve().parents[1] / "greaterwms" / "settings.py")
_DB = os.environ.get("WMS_DRILL_DB", "")

if not _DB:
    raise RuntimeError("WMS_DRILL_DB 未设置：演练必须显式指定目标库，避免误连业务库")

_spec = importlib.util.spec_from_file_location("_wms_base_settings", _BASE)
_base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_base)

# 复制基础配置（中间件、INSTALLED_APPS 等），只覆盖数据库
for _k, _v in vars(_base).items():
    if _k.isupper():
        globals()[_k] = _v

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": _DB,
        "USER": "postgres",
        "PASSWORD": "",
        "HOST": "",
        "PORT": "5432",
        # 与部署建议一致：演练库带上超时参数，否则严格预检会因"未设置"而拒绝，
        # 那样演练就不能代表生产环境。
        "OPTIONS": {"options": "-c lock_timeout=5000 -c statement_timeout=30000"},
    }
}
