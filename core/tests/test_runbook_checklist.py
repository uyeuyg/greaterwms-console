"""上线清单的机器校验：表里说"机器可验"的，入口必须真实存在。

为什么需要这条测试：
清单最容易烂的方式不是写错，而是"写着已验证、入口早就删了"。
半年后有人照单执行，跑一条不存在的命令，才发现清单不可信——那时信任已经没了。

本测试解析 `docs/runbook/checklist.md` 的表格：
1. 行数不能太少（防止表格被清空后退化成"永远通过"）；
2. 每条标"机器"的行，其"验证入口"里提到的脚本/命令必须真实存在；
3. 每条标"只能人工"的行，不允许再挂机器入口（否则语义含糊）。
"""

import pathlib
import re

from django.core.management import get_commands
from django.test import TestCase

ROOT = pathlib.Path(__file__).resolve().parents[2]
CHECKLIST = ROOT / "docs" / "runbook" / "checklist.md"

ROW = re.compile(r"^\|\s*([A-D]\d+)\s*\|([^|]*)\|([^|]*)\|([^|]*)\|([^|]*)\|", re.M)
# 不能用"只匹配合法文件名"的正则：写错的名字（含中文、全角、拼写错误）会匹配不上，
# 于是"没匹配到"被当成"没有脚本要检查"，检查器静默失效。改为宽松捕获再判存在性。
SCRIPT = re.compile(r"scripts/([^\s|`)]+)")
COMMAND = re.compile(r"manage\.py\s+([a-z_]+)")
TESTTARGET = re.compile(r"manage\.py\s+test\s+([A-Za-z0-9_.]+)")


class RunbookChecklistTest(TestCase):
    def setUp(self):
        self.text = CHECKLIST.read_text(encoding="utf-8")
        self.rows = ROW.findall(self.text)

    def test_checklist_is_not_empty(self):
        self.assertGreaterEqual(
            len(self.rows), 15,
            f"只解析到 {len(self.rows)} 行，清单可能被清空或格式被改坏",
        )

    def test_machine_rows_point_to_existing_entries(self):
        commands = get_commands()
        problems = []

        for rid, step, judge, entry, expect in self.rows:
            if "机器" not in judge:
                continue
            if not entry.strip():
                problems.append(f"{rid} 标为机器验证但没有写入口")
                continue

            for script in SCRIPT.findall(entry):
                if not (ROOT / "scripts" / script).exists():
                    problems.append(f"{rid} 引用了不存在的脚本 scripts/{script}")

            for target in TESTTARGET.findall(entry):
                module = target.split(".")[0]
                if module not in {"core", "inventory", "asn", "dn", "stock", "tests"}:
                    problems.append(f"{rid} 的测试目标 {target} 不像项目内模块")

            for cmd in COMMAND.findall(entry):
                if cmd == "test":
                    continue
                if cmd not in commands:
                    problems.append(f"{rid} 引用了不存在的命令 manage.py {cmd}")

        self.assertEqual(problems, [], "清单与实现不一致：\n" + "\n".join(problems))

    def test_machine_rows_define_expected_conclusion(self):
        """机器可验的步骤必须写清"输出应该长什么样"，否则等于没标准。"""
        problems = []
        for rid, _step, judge, entry, expect in self.rows:
            if "机器" not in judge:
                continue
            if not expect.strip() or "待补" in expect:
                problems.append(f"{rid} 没有定义期望结论（入口：{entry.strip()[:40]}）")
        self.assertEqual(problems, [], "\n".join(problems))

    def test_manual_rows_have_no_machine_entry(self):
        problems = []
        for rid, _step, judge, entry, _expect in self.rows:
            if "只能人工" not in judge:
                continue
            if SCRIPT.search(entry) or COMMAND.search(entry):
                problems.append(f"{rid} 标为只能人工，却又挂了机器入口：{entry.strip()}")
        self.assertEqual(problems, [], "\n".join(problems))

    def test_semi_auto_items_state_human_part(self):
        """半自动项必须写清"机器只做一半"。

        C3/B6/C5 原本是纯人工，现在由命令承担可机器化的那部分；
        如果措辞里只剩"机器"，读者会以为跑一条命令就够了。
        """
        semi = [r for r in self.rows if "半自动" in r[2]]
        self.assertGreaterEqual(
            len(semi), 3,
            "半自动项少于 3 条：如果确实已全自动化，请同时更新本守卫并说明理由",
        )
        for rid, _step, judge, _entry, _expect in semi:
            self.assertIn(
                "人工", judge,
                f"{rid} 标为半自动却没写人工仍需做什么——机器只能承担一半",
            )

    def test_has_explicit_manual_items(self):
        """必须承认存在人工步骤。若一条都没有，多半是被"美化"成全自动了。"""
        manual = [r for r in self.rows if "只能人工" in r[2]]
        self.assertGreaterEqual(
            len(manual), 3,
            "清单里没有任何'只能人工'项，可能是把人工判断伪装成了自动验证",
        )
