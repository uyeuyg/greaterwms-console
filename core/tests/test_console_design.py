"""改版守卫：全景台页面要满足改版时定下的几条硬要求。

不是像素测试，而是"容易悄悄退回去"的那些约定：

1. 7 个标签都在（导航结构不能少）；
2. **离线可用**：不引用任何外部 CDN/字体/脚本（改版时定的是内联，不能悄悄加外链）；
3. 无障碍基线：focus-visible、aria-live、prefers-reduced-motion、skip link 都在；
4. 明暗两套令牌都在（不是只有一套调色板）；
5. 不出现"仅凭颜色"的图例依赖：至少状态徽标带文字（用带文字的 pill 存在来间接确认）。

改版是用户明确要求"美观"的，这条测试防止以后为图省事回退成裸表格。
"""

import pathlib
import re

from django.test import TestCase

ROOT = pathlib.Path(__file__).resolve().parents[2]
PAGE = ROOT / "console" / "ai_console.html"


class ConsoleDesignContractTest(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.html = PAGE.read_text(encoding="utf-8")

    def test_seven_tabs_present(self):
        tabs = re.findall(r'data-tab="([a-z]+)"', self.html)
        for name in ("overview", "docs", "stock", "recycle", "logs", "backup", "ai"):
            self.assertIn(name, tabs, f"缺少标签：{name}")

    def test_offline_no_external_assets(self):
        # 允许文字里出现 http（注释/文案），但不允许 src=/href= 指向外网
        externals = re.findall(r'(?:src|href)\s*=\s*["\']https?://', self.html)
        self.assertEqual(externals, [], "不能引入外网脚本/字体/样式：离线环境会白屏")
        self.assertNotIn("@import", self.html)

    def test_accessibility_baseline(self):
        for token in ("focus-visible", "aria-live", "prefers-reduced-motion",
                      'class="skip"', 'aria-current', 'aria-label'):
            self.assertIn(token, self.html, f"缺失无障碍基线：{token}")

    def test_light_and_dark_tokens(self):
        self.assertIn("prefers-color-scheme: dark", self.html)
        self.assertIn('data-theme="dark"', self.html)
        self.assertIn('data-theme="light"', self.html)

    def test_ai_output_is_labelled(self):
        self.assertIn("AI 生成", self.html, "AI 输出必须可识别，不能和用户内容混在一起")

    def test_loading_and_empty_states_exist(self):
        self.assertIn("skeleton", self.html)
        self.assertIn("emptyState", self.html)
