"""新人视角文档测试：START-HERE 必须能独立成立。

约束（都能机器判）：
1. 文件存在，且覆盖五个核心问题（阶段/双写/下一步/排查/可回退）；
2. 引用的文档路径真实存在（由既有 docs 门禁保证，这里额外抽查关键几条）；
3. 提到的三个"一键命令"必须真实存在（脚本文件 / 管理命令）；
4. 里面写的"9 处取舍"必须与决策记录条数一致——数字最容易过期。

不做这条测试的话，交接文档会随代码演进慢慢说谎，而它恰恰是新人唯一的入口。
"""

import pathlib
import re

from django.core.management import get_commands
from django.test import TestCase

ROOT = pathlib.Path(__file__).resolve().parents[2]
START = ROOT / "docs" / "START-HERE.md"
DECISIONS = ROOT / "docs" / "decisions" / "2026-12-13-legacy-behavior-decisions.md"

REQUIRED_TOPICS = ("现在处于什么阶段", "为什么会有", "下一步该做什么", "出问题从哪查", "可以改回来")


class StartHereDocTest(TestCase):
    def setUp(self):
        self.text = START.read_text(encoding="utf-8")

    def test_covers_five_questions(self):
        missing = [t for t in REQUIRED_TOPICS if t not in self.text]
        self.assertEqual(missing, [], f"START-HERE 缺少必备章节：{missing}")

    def test_referenced_docs_exist(self):
        for rel in sorted(set(re.findall(r"docs/[\w/\-.]+\.md", self.text))):
            self.assertTrue((ROOT / rel).exists(), f"引用了不存在的文档：{rel}")

    def test_one_shot_commands_exist(self):
        for script in re.findall(r"scripts/([\w./-]+\.sh)", self.text):
            self.assertTrue((ROOT / "scripts" / script).exists(),
                            f"引用了不存在的脚本：scripts/{script}")
        commands = get_commands()
        for cmd in re.findall(r"manage\.py\s+([a-z_]+)", self.text):
            self.assertIn(cmd, commands, f"引用了不存在的命令：{cmd}")

    def test_decision_count_matches_record(self):
        """START-HERE 说"9 处取舍"，决策记录里就必须有 D1~D9。"""
        declared = re.search(r"(\d+)\s*处旧行为取舍", self.text)
        self.assertIsNotNone(declared, "没有写清取舍条数（读者无法判断完整度）")
        n = int(declared.group(1))

        decisions = DECISIONS.read_text(encoding="utf-8")
        found = sorted(set(re.findall(r"^## (D\d+)\.", decisions, re.M)))
        self.assertEqual(
            n, len(found),
            f"START-HERE 写 {n} 处，决策记录实际 {len(found)} 条（{found}）",
        )

    def test_stage_table_mentions_pending_items(self):
        """阶段表必须显式写出"未开始"的项，否则读者会以为全做完了。"""
        self.assertIn("未开始", self.text)
        self.assertRegex(self.text, r"多仓")
