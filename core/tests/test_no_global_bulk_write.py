"""结构性守卫：源码里不许出现无条件全库删除/更新。

为什么用"文本禁令"而不是靠人 review：`.objects.all().delete()` 看上去很普通，
review 时很容易滑过去——而它一旦出现在多租户表上，就是**一次导入清空所有租户**。

本轮实际抓到两处（导入主数据、盘点列表），都是"作者知道要隔离、只漏了这一行"。
所以把这条做成红线：要写全库操作，必须显式改写并说明理由（那时就会有人问一句"为什么"）。
"""

import pathlib

from django.test import TestCase

ROOT = pathlib.Path(__file__).resolve().parents[2]
SKIP_PARTS = {"migrations", "__pycache__", ".git", "node_modules", "venv"}

BANNED = (".objects.all().delete()", ".objects.all().update(")


class NoGlobalBulkWriteTest(TestCase):
    def test_no_unscoped_bulk_write(self):
        hits = []
        for path in ROOT.rglob("*.py"):
            if any(p in SKIP_PARTS for p in path.parts):
                continue
            rel = path.relative_to(ROOT)
            if rel.parts[0] == "tests" or path.name.startswith("test_") or "tests_" in path.name:
                continue
            text = path.read_text(encoding="utf-8")
            for i, line in enumerate(text.splitlines(), 1):
                for bad in BANNED:
                    if bad in line:
                        hits.append(f"{rel}:{i}  {line.strip()[:70]}")
        self.assertEqual(
            hits, [],
            "出现无条件的全库写操作（多租户表上等于清空/改写所有租户）：\n"
            + "\n".join(hits)
            + "\n如果确实是单租户表或系统级数据，请改成显式 filter 并在此处说明理由。",
        )
