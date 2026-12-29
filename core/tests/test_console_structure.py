"""结构守卫：7 个标签页必须是 `main` 的直接子元素，且标签配对不能错。

起因：改版后 `库存分布` 那块的 `<header>` 写成了 `</div>`，浏览器把后面的 6 个
section 全吞进了第一个 section —— CSS/JS 选择器全部错位，页面一塌糊涂，
但接口测试全绿（HTML 结构错了它测不出来）。改版实测才看见。
"""

import pathlib
from html.parser import HTMLParser

from django.test import TestCase

PAGE = pathlib.Path(__file__).resolve().parents[2] / "console" / "ai_console.html"

VOID = {"meta", "link", "br", "hr", "img", "input", "source", "area", "base", "col",
        "embed", "param", "track", "wbr"}


class _Sections(HTMLParser):
    """记录 main 的直接子 section id，同时检查标签嵌套是否合法(对不上的 close 记为错)。"""

    def __init__(self):
        super().__init__()
        self.stack: list[str] = []
        self.main_depth = None
        self.direct_sections: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in VOID:
            return
        a = dict(attrs)
        if tag == "main":
            self.main_depth = len(self.stack)
        elif tag == "section" and self.main_depth is not None and len(self.stack) == self.main_depth + 1:
            self.direct_sections.append(a.get("id", ""))
        self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if not self.stack:
            self.errors.append(f"多余的 </{tag}>")
            return
        top = self.stack.pop()
        if top != tag:
            self.errors.append(f"标签错配：期望 </{top}>，遇到 </{tag}>")
            # 容错：把错的那层弹掉，帮助继续扫描
            if tag in self.stack:
                while self.stack and self.stack.pop() != tag:
                    pass


class ConsoleStructureTest(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.html = PAGE.read_text(encoding="utf-8")
        cls.p = _Sections()
        cls.p.feed(cls.html)

    def test_no_mismatched_tags(self):
        self.assertEqual(self.p.errors, [], f"HTML 标签错配：{self.p.errors[:3]}")

    def test_seven_sections_are_direct_children_of_main(self):
        self.assertEqual(self.p.direct_sections, [
            "tab-overview", "tab-docs", "tab-stock", "tab-recycle",
            "tab-logs", "tab-backup", "tab-ai",
        ])

    def test_theme_control_is_visible_and_defaults_to_system(self):
        self.assertIn('id="themeSeg"', self.html)
        for label in ("跟随系统", "浅色", "深色"):
            self.assertIn(label, self.html)
        self.assertNotIn('id="themeBtn"', self.html)  # 旧的隐晦 ◐ 按钮已移除
        self.assertIn('localStorage.getItem("wms-theme") || "auto"', self.html)
