"""守卫：验收的验收脚本要保留三层覆盖，且必须打印证据行。

它平时不进 acceptance（跑一次几分钟），所以更需要一条"它自己没退化"的检查：
用例少了、或者证据行被删掉，都意味着它下次跑出 ALL BITE 也不可信。
"""

import pathlib

from django.test import TestCase

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "verify_acceptance_bites.sh"


class AcceptanceBitesTest(TestCase):
    def setUp(self):
        self.text = SCRIPT.read_text(encoding="utf-8")

    def test_three_layers_still_covered(self):
        cases = self.text.count('work "')
        self.assertGreaterEqual(cases, 3, "变异用例少了：三层（端到端/并发/单元）都要有")

    def test_each_layer_present(self):
        for keyword in ("verify_flow.sh", "run_concurrency_pg.sh", "test_write_atomicity"):
            self.assertIn(keyword, self.text, f"缺少这一层：{keyword}")

    def test_prints_evidence_for_bites(self):
        self.assertIn("←", self.text, "必须打印真正失败的那条断言，否则 BITE 不可信")
        self.assertIn("BITES=ALL BITE", self.text)

    def test_restores_and_rechecks(self):
        self.assertIn("恢复后验收通过", self.text, "恢复后必须复跑，防止把恢复失败当成咬住")
