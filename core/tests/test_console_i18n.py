"""控制台多语言守卫。

不是"翻译好不好看"的测试，而是防悄悄退化/防投毒的硬约束：

1. 语言包必须是**单个纯数据赋值**（`window.WMS_I18N = {...};`），不能被塞脚本；
2. 17 种语言键集合、占位符必须与中文基准完全一致（漏翻 = 界面露出 key 名）；
3. 文案里不能出现 HTML 标签 / 事件属性 / javascript: / 外链（除示例占位 URL）；
4. 页面引用的每个 key 都要在字典里，字典里也不留没人用的死键（状态键动态拼，单独核对）。
"""

import json
import pathlib
import re

from django.test import TestCase

ROOT = pathlib.Path(__file__).resolve().parents[2]
PAGE = ROOT / "console" / "ai_console.html"
I18N = ROOT / "console" / "i18n.js"

REQUIRED_LANGS = {
    "zh-CN", "zh-TW", "en", "ja", "ko", "de", "fr", "es", "pt-BR", "it",
    "ru", "ar", "tr", "vi", "th", "id", "hi",
}
# stateLabel() 动态拼出来的键
STATUS_KEYS = ([f"status.asn.{s}" for s in (1, 2, 3, 4, 5, 9)]
               + [f"status.dn.{s}" for s in (1, 2, 3, 4, 5, 6, 9)])
POISON = re.compile(
    r"(?i)<\s*/?\s*(script|iframe|img|svg|object|embed)|javascript\s*:"
    r"|on[a-z]+\s*=|eval\s*\(|document\.|\bwindow\.|fetch\s*\(|XMLHttpRequest|import\s*\(")
PLACEHOLDER = re.compile(r"\{(\w+)\}")
KEY_LITERAL = re.compile(
    r'"((?:app|nav|top|lang|demo|common|doc|unit|meta|status|overview|docs|stock|recycle|logs|backup|ai)\.[A-Za-z0-9_.]+)"')


def load_i18n():
    raw = I18N.read_text(encoding="utf-8")
    prefix = "window.WMS_I18N = "
    assert raw.startswith(prefix), "i18n.js 必须是一个纯数据赋值"
    body = raw[len(prefix):].rstrip()
    assert body.endswith(";"), "i18n.js 结尾必须是分号"
    return json.loads(body[:-1])


class I18nDictionaryTest(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.data = load_i18n()
        cls.messages = cls.data["messages"]
        cls.zh = cls.messages["zh-CN"]
        cls.html = PAGE.read_text(encoding="utf-8")

    def test_single_pure_data_assignment(self):
        raw = I18N.read_text(encoding="utf-8")
        m = re.fullmatch(r"window\.WMS_I18N = \{.*\};\n?", raw, re.S)
        self.assertIsNotNone(m, "i18n.js 只能是单个 JSON 对象赋值，不能夹带其它代码")
        self.assertNotIn("</script", raw.lower())

    def test_at_least_fifteen_languages_and_required_present(self):
        langs = set(self.messages)
        self.assertGreaterEqual(len(langs), 15)
        self.assertTrue(REQUIRED_LANGS.issubset(langs), f"缺少语言：{REQUIRED_LANGS - langs}")
        self.assertEqual(set(self.data["names"]), langs, "语言下拉名必须与字典一致")
        for lang in langs:
            self.assertTrue(self.data["names"][lang].strip(), lang)
        self.assertIn("ar", self.data.get("rtl", []), "阿拉伯语必须是 RTL")

    def test_every_language_has_exact_same_keys(self):
        base = set(self.zh)
        self.assertGreater(len(base), 200)
        for lang, msgs in self.messages.items():
            self.assertEqual(set(msgs), base, f"{lang} 键集合与 zh-CN 不一致")
            for k, v in msgs.items():
                self.assertIsInstance(v, str, f"{lang}.{k}")
                self.assertTrue(v.strip(), f"{lang}.{k} 为空")
                self.assertLessEqual(len(v), 800, f"{lang}.{k} 过长")

    def test_placeholders_match_chinese_baseline(self):
        for lang, msgs in self.messages.items():
            for k, zh_v in self.zh.items():
                want = sorted(PLACEHOLDER.findall(zh_v))
                got = sorted(PLACEHOLDER.findall(msgs[k]))
                self.assertEqual(got, want, f"{lang}.{k} 占位符不一致：{got} vs {want}")

    def test_no_script_or_html_injection(self):
        for lang, msgs in self.messages.items():
            for k, v in msgs.items():
                self.assertIsNone(POISON.search(v), f"{lang}.{k} 含可疑内容：{v[:60]}")
                self.assertNotIn("<", v, f"{lang}.{k}")
                self.assertNotIn(">", v, f"{lang}.{k}")
                if k == "ai.config.baseUrlPh":
                    self.assertEqual(v, "https://api.example.com/v1")
                else:
                    self.assertNotIn("http://", v, f"{lang}.{k} 不该有外链")
                    self.assertNotIn("https://", v, f"{lang}.{k} 不该有外链")

    def test_status_keys_present(self):
        for key in STATUS_KEYS:
            self.assertIn(key, self.zh, f"缺少状态键：{key}")
            for lang, msgs in self.messages.items():
                self.assertIn(key, msgs, f"{lang} 缺少 {key}")

    def test_page_key_references_exist_and_no_dead_keys(self):
        refs = set(KEY_LITERAL.findall(self.html))
        self.assertGreater(len(refs), 100)
        missing = refs - set(self.zh)
        self.assertEqual(missing, set(), f"页面引用了字典里没有的 key：{sorted(missing)}")
        used = refs | set(STATUS_KEYS)
        dead = set(self.zh) - used
        self.assertEqual(dead, set(), f"字典里有页面没用到的死键：{sorted(dead)}")

    def test_page_wiring(self):
        self.assertIn('src="/ai/console/i18n.js"', self.html)
        self.assertIn('id="langLayer"', self.html)
        self.assertIn('id="langGrid"', self.html)
        self.assertIn('id="langBtn"', self.html)
        self.assertNotIn('id="langSel"', self.html, "顶栏下拉已移除，改为首次进入的语言引导层")
        self.assertNotIn('src="http://', self.html)
        self.assertNotIn('src="https://', self.html)
        self.assertIn('localStorage.setItem("wms-lang"', self.html)
        self.assertIn('localStorage.getItem("wms-lang")', self.html)
        self.assertIn('root.dir = RTL.has(lang) ? "rtl" : "ltr"', self.html)
        self.assertIn('stateLabel(', self.html)
        self.assertIn('t("common.timeout")', self.html)
        self.assertIn('openLangLayer(true)', self.html)
        self.assertIn('role="dialog"', self.html)
        self.assertIn('aria-modal="true"', self.html)
        # 只读请求的冷启动重试（写请求不自动重放）；示例态自动重连直到后端恢复
        self.assertIn('const limit = ms || 8000;', self.html)
        self.assertIn('if (method !== "GET") throw err;', self.html)
        self.assertNotIn("lastError", self.html)
        self.assertIn('if (demo) exitDemo();', self.html)
        self.assertIn('await req("GET", "/ai/api/overview/", undefined, 4000);', self.html)
        self.assertIn('if (demo) enterDemo();', self.html)

    def test_first_run_onboarding_gated_by_saved_choice(self):
        # 只有本地没有有效 wms-lang 才自动弹层；选过一次后不再弹
        self.assertRegex(self.html, r"if \(!\(saved && LANGS\.includes\(saved\)\)\) openLangLayer\(true\);")
        # 引导层默认隐藏（靠脚本打开），JS 未执行时不挡页面
        self.assertRegex(self.html, r'id="langLayer"[^>]*\bhidden\b')
        # 必选层不能靠 Esc/点遮罩绕过
        self.assertIn("if (!langRequired) closeLangLayer(false);", self.html)
        self.assertIn("e.target === $(\"langLayer\") && !langRequired", self.html)

    def test_language_layer_uses_plain_buttons(self):
        # 每个语言一项：按钮带 data-lang，点击即 setLang 并关闭
        self.assertIn('data-lang="${esc(l)}"', self.html)
        self.assertIn("setLang(b.dataset.lang)", self.html)
        self.assertIn('class="lang-opt"', self.html)

    def test_lang_layer_keys_exist_in_all_languages(self):
        for key in ("lang.title", "lang.sub", "lang.note"):
            for lang, msgs in self.messages.items():
                self.assertIn(key, msgs, f"{lang} 缺少 {key}")


class I18nRouteTest(TestCase):
    def test_route_serves_dictionary_bytes(self):
        r = self.client.get("/ai/console/i18n.js")
        self.assertEqual(r.status_code, 200)
        self.assertIn("javascript", r["Content-Type"])
        self.assertEqual(r.content, I18N.read_bytes())

    def test_console_page_renders_token_and_language_layer(self):
        r = self.client.get("/ai/console/?token=demo-token")
        self.assertEqual(r.status_code, 200)
        html = r.content.decode("utf-8")
        self.assertIn('value="demo-token"', html)
        self.assertIn('id="langLayer"', html)
        self.assertIn('id="langGrid"', html)
        self.assertNotIn('id="langSel"', html)
        self.assertIn("/ai/console/i18n.js", html)
