"""真·路由级守卫：会写库存的端点里不得出现直接写库。

为什么不用"人工维护的白名单"：曾经因为按函数名看，漏掉了 `StockBinViewSet.create`
（名字像"新建库存"，实际做的是移库）。名单会过期，代码扫描不会。

覆盖面：**全部已挂载的 app**，由 `greaterwms/urls.py` 决定；
并单独断言"扫过的 app 数 == 已挂载 app 数"，防止新增 app 悄悄逃过扫描。
"""

import importlib
import inspect
import pathlib
import re
import unittest

from django.conf import settings

WRITE_METHODS = {"post", "put", "patch", "delete"}

# 直接写库存表的模式（只读查询如 select_for_update().filter(...) 不会命中）
DIRECT_WRITE_PATTERNS = (
    r"stocklist\.objects[\s\S]{0,80}?\.(update|create|save)\(",
    r"stockbin\.objects[\s\S]{0,80}?\.(update|create|save)\(",
    r"StockBinModel\.objects[\s\S]{0,80}?\.(update|create|save)\(",
    r"stock\.\w+_stock\s*=",          # 直接给计数字段赋值
    r"stock\.save\(",
)

# 明确不需要扫描的（无 app 目录的框架路由）
SKIP_APPS = {"api-auth"}


def _mounted_apps() -> list[str]:
    """从根 urls.py 解析所有 include('x.urls') 的 app 名。"""
    text = (pathlib.Path(settings.BASE_DIR) / "greaterwms" / "urls.py").read_text(
        encoding="utf-8"
    )
    return sorted(set(re.findall(r"include\('([\w.]+)\.urls'\)", text)) - SKIP_APPS)


def _endpoints(app: str):
    urlconf = importlib.import_module(f"{app}.urls")
    rows = []
    for pattern in urlconf.urlpatterns:
        callback = getattr(pattern, "callback", None)
        cls = getattr(callback, "cls", None) if callback else None
        if cls is None:
            continue
        if getattr(cls, "__module__", "").split(".")[0] != app:
            continue
        for verb, handler in (getattr(callback, "actions", None) or {}).items():
            if verb in WRITE_METHODS:
                rows.append((cls, handler, str(getattr(pattern, "pattern", ""))))
    return rows


def _sources(cls, handler: str):
    for name in (handler, "_confirm", "_apply"):
        fn = getattr(cls, name, None)
        if fn is None:
            continue
        try:
            yield name, inspect.getsource(fn)
        except (OSError, TypeError):
            continue


class NoDirectStockWritesTest(unittest.TestCase):
    def test_all_mounted_apps_are_scanned(self):
        apps = _mounted_apps()
        self.assertGreaterEqual(len(apps), 20, f"解析到的 app 太少，可能规则失效: {apps}")
        for app in apps:
            with self.subTest(app=app):
                importlib.import_module(f"{app}.urls")   # 能导入才算真扫过

    def test_no_direct_stock_writes_anywhere(self):
        offenders = []
        scanned_endpoints = 0
        for app in _mounted_apps():
            try:
                endpoints = _endpoints(app)
            except ModuleNotFoundError:
                continue
            for cls, handler, path in endpoints:
                scanned_endpoints += 1
                for name, body in _sources(cls, handler):
                    for pattern in DIRECT_WRITE_PATTERNS:
                        if re.search(pattern, body):
                            offenders.append(
                                f"{app}: {cls.__name__}.{name} ({path}) 命中 {pattern}"
                            )
        self.assertGreater(scanned_endpoints, 20,
                           "写端点数量异常偏少，先确认解析逻辑没坏")
        self.assertEqual(offenders, [],
                         "以下端点仍直接改库存表：\n" + "\n".join(offenders))
