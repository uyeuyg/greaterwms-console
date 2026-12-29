"""演练脚本共用：把 Django 指向一个**独立 PostgreSQL 库**。

为什么单独抽出来：
回滚演练脚本第一版在 `django.setup()` 之后才改 `settings.DATABASES`，
结果连接仍指向 SQLite，迁移和种子都写进了开发库——而"校验失败"又被当成
"被破坏的库校验不通过"，演练给出了假通过。

这里把"先定库、再 setup、并断言引擎"固化成一处，避免每个脚本各写一遍、各踩一次。
"""

from __future__ import annotations

import importlib.util
import os
import sys
import types
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
BASE_SETTINGS = str(_ROOT / "greaterwms" / "settings.py")
PROJECT_ROOT = str(_ROOT)


FORBIDDEN_NAMES = {"wms", "postgres", "template0", "template1"}
SAFE_MARKERS = ("drill", "probe", "test", "tmp", "rollback")


def validate_target(db: str) -> str:
    """检查演练目标库名，不合格就带着人话退出（纯函数，便于单测）。"""
    if not db:
        raise SystemExit(
            "\n[演练中止] 没有指定目标库。\n"
            "演练脚本会写数据（建表、造种子、故意制造差异），不允许连默认库。\n"
            "请显式指定一个独立的 PostgreSQL 库，例如：\n"
            "    sudo -u postgres createdb wms_flow_probe\n"
            "    WMS_DRILL_DB=wms_flow_probe python scripts/flow_drill.py seed\n"
        )

    name = str(db).strip()
    if name.lower() in FORBIDDEN_NAMES:
        raise SystemExit(
            f"\n[演练中止] 目标库名 {name!r} 看起来是业务库/系统库。\n"
            "演练会写数据、也会故意制造差异，落在这里等于破坏生产。\n"
            "请换一个独立库（名字里带 drill/probe/test），或用 WMS_DRILL_DB 指向专用库。\n"
        )

    if not any(m in name.lower() for m in SAFE_MARKERS):
        import os

        if os.environ.get("WMS_DRILL_ALLOW_ANY") != "1":
            raise SystemExit(
                f"\n[演练中止] 目标库名 {name!r} 不像演练库（没有 "
                f"{'/'.join(SAFE_MARKERS)} 之一）。\n"
                "如果你确定这是个空库、且与业务库无关，可以显式放行：\n"
                f"    WMS_DRILL_ALLOW_ANY=1 WMS_DRILL_DB={name} python scripts/flow_drill.py seed\n"
            )
    return name



def explain_db_error(exc: Exception, db: str) -> str:
    """把数据库连接类异常翻译成"下一步做什么"（纯函数，便于单测）。"""
    raw = str(exc)
    low = raw.lower()
    head = f"\n[演练中止] 连不上演练库 {db!r}。"

    if "does not exist" in low and "database" in low:
        return (
            head + "\n这个库还不存在。先建一个（演练库与业务库必须分开）：\n"
            f"    sudo -u postgres createdb {db}\n"
            f"    WMS_DRILL_DB={db} python scripts/flow_drill.py migrate\n"
            f"\n原始错误：{raw.splitlines()[0] if raw else exc!r}"
        )
    if ("could not connect" in low or "connection refused" in low
            or "no such file or directory" in low or "timeout" in low):
        return (
            head + "\n可能是 PostgreSQL 没启动，或 socket 路径不对。依次确认：\n"
            "    1) sudo service postgresql status     # 是否 running\n"
            "    2) pg_isready                          # 能不能连\n"
            "    3) echo \$PGHOST                       # socket 目录（Ubuntu 通常 /var/run/postgresql）\n"
            f"\n原始错误：{raw.splitlines()[0] if raw else exc!r}"
        )
    if "authentication" in low or "password" in low or "role" in low:
        return (
            head + "\n认证/角色不对。演练脚本默认用本机 postgres 用户与空密码，\n"
            "如果本机不是这个配置，请改用：\n"
            f"    sudo -u postgres env WMS_DRILL_DB={db} python scripts/flow_drill.py seed\n"
            f"\n原始错误：{raw.splitlines()[0] if raw else exc!r}"
        )
    return head + f"\n原始错误：{raw}"


def setup(db: str):
    """把 Django 指向 PostgreSQL 的 db，返回 django 模块。"""
    db = validate_target(db)

    if PROJECT_ROOT not in sys.path:
        sys.path.insert(0, PROJECT_ROOT)

    spec = importlib.util.spec_from_file_location("_wms_base", BASE_SETTINGS)
    base = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(base)

    module = types.ModuleType("drill_settings")
    for key, value in vars(base).items():
        if key.isupper():
            setattr(module, key, value)
    module.DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": db,
            "USER": "postgres",
            "PASSWORD": "",
            "HOST": "",
            "PORT": "5432",
        }
    }
    sys.modules["drill_settings"] = module
    os.environ["DJANGO_SETTINGS_MODULE"] = "drill_settings"

    import django

    django.setup()

    from django.db import InterfaceError, OperationalError, connection

    try:
        vendor = connection.vendor
    except (OperationalError, InterfaceError) as exc:
        # 最常见的失败都发生在这里：库不存在 / PG 没起 / 认证失败。
        # 给"下一步做什么"，而不是把 OperationalError 原文甩给操作人。
        print(explain_db_error(exc, db), file=sys.stderr)
        raise SystemExit(4) from exc

    if vendor != "postgresql":
        print(f"连接的不是 PostgreSQL 而是 {vendor}，演练无效", file=sys.stderr)
        raise SystemExit(4)

    print(f"[演练] 库={db}（独立库，会写数据）", flush=True)
    return django
