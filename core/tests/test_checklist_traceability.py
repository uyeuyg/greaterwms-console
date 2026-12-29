"""清单 → 自动化 的可追溯性：每个"机器"步骤都要能在某处被执行。

只验证"入口存在"仍不够：入口存在但它没被任何验收/演练调用，就只是"文档里写着"。
本测试把这条链子接上：

    清单里的机器步骤
      -> 引用脚本        -> 必须出现在 scripts/acceptance.sh 的步骤里
      -> 引用管理命令    -> 必须出现在 scripts/verify_flow.sh 的调用里
      -> 引用测试模块    -> 必须能在 manage.py test 下找到（存在性由另一个测试保证）

不满足的必须写进 EXEMPTIONS 并给出理由——**显式豁免**比"悄悄漏掉"安全得多。
"""

import pathlib
import re

from django.test import TestCase

ROOT = pathlib.Path(__file__).resolve().parents[2]
CHECKLIST = ROOT / "docs" / "runbook" / "checklist.md"
ACCEPTANCE = ROOT / "scripts" / "acceptance.sh"
FLOW = ROOT / "scripts" / "verify_flow.sh"

ROW = re.compile(r"^\|\s*([A-E]\d+)\s*\|([^|]*)\|([^|]*)\|([^|]*)\|([^|]*)\|", re.M)
SCRIPT = re.compile(r"scripts/([^\s|`)]+)")
COMMAND = re.compile(r"manage\.py\s+([a-z_]+)")

# 显式豁免：这些步骤的"执行"不在 acceptance/flow 里，理由必须写清
EXEMPTIONS = {
    "A6": "该检查是 preflight 的一项子输出，执行入口即 A1（已在 flow 中跑）",
    "A7": "本行就是 acceptance 本身，不能自己调自己",
    "C1": "切换闸门需要一份'24 小时内备份'，验收环境不制造真实备份，按需人工执行",
}


class ChecklistTraceabilityTest(TestCase):
    def setUp(self):
        self.text = CHECKLIST.read_text(encoding="utf-8")
        self.rows = ROW.findall(self.text)
        self.acceptance = ACCEPTANCE.read_text(encoding="utf-8")
        self.flow = FLOW.read_text(encoding="utf-8")

    def test_every_machine_row_is_executed_somewhere(self):
        # 入口写"同 B4 输出"时，解析成被引用行的入口，否则会被误判成"没写入口"
        entries = {r[0]: r[3] for r in self.rows}
        for rid, entry in list(entries.items()):
            m = re.match(r"^\s*同\s*([A-D]\d+)", entry)
            if m and m.group(1) in entries:
                entries[rid] = entries[m.group(1)]
        # 被引用行的入口可能同样可执行，逐级解析一次即可（清单只有两层）

        problems = []
        for rid, _step, judge, entry, _expect in self.rows:
            # 「只能人工」是权威标记：D1 这类"人决定 + 机器给指标"的行，
            # 判定列会同时出现两个词。出现"只能人工"就不按机器项要求入口。
            if "只能人工" in judge:
                continue
            if "机器" not in judge:
                continue
            if rid in EXEMPTIONS:
                continue
            entry = entries.get(rid, entry)

            checked = False
            for script in SCRIPT.findall(entry):
                if script in self.acceptance:
                    checked = True
                else:
                    problems.append(
                        f"{rid} 引用的 scripts/{script} 没有被 acceptance.sh 调用"
                    )

            for cmd in COMMAND.findall(entry):
                if cmd == "test":
                    checked = True
                    continue
                # 演练脚本通过包装函数调用（`manage preflight ...`），
                # 所以不能找 "manage.py cmd"，要找 "manage cmd" 形式的调用
                if re.search(rf"(?m)^\s*manage\s+{cmd}\b", self.flow, re.M):
                    checked = True
                else:
                    problems.append(f"{rid} 引用的命令 {cmd} 没有被 verify_flow.sh 调用")

            if not checked and not SCRIPT.search(entry) and not COMMAND.search(entry):
                problems.append(f"{rid} 标为机器验证，但入口既不引用脚本也不引用命令")

        self.assertEqual(problems, [], "清单与自动化脱节：\n" + "\n".join(problems))

    def test_referenced_test_modules_exist(self):
        """清单引用的测试模块必须真的存在。

        只标记 `checked=True` 是不够的：模块被删掉、改名、或从一开始就写错，
        清单会继续声称"已由测试保证"，而门禁全绿——这是最危险的一类腐烂。
        """
        import importlib.util

        modules = set()
        for _rid, _step, _judge, entry, _expect in self.rows:
            for mod in re.findall(r"manage\.py\s+test\s+([\w.]+)", entry):
                modules.add(mod)

        missing = [m for m in sorted(modules) if importlib.util.find_spec(m) is None]
        self.assertEqual(missing, [],
                         "清单引用了不存在的测试模块：" + ", ".join(missing))
        self.assertTrue(modules, "清单里没有任何测试模块引用，说明校验对象为空")

    def test_exemptions_have_reasons(self):
        for rid, reason in EXEMPTIONS.items():
            self.assertTrue(reason.strip(), f"{rid} 的豁免没有写理由")
            self.assertIn(rid, [r[0] for r in self.rows], f"{rid} 已不在清单里，豁免应删除")

    def test_exemptions_are_few(self):
        """豁免过多说明清单在自我安慰：写了很多步骤，实际几乎没被执行。"""
        machine = [r[0] for r in self.rows if "机器" in r[2]]
        self.assertLessEqual(
            len(EXEMPTIONS), max(3, len(machine) // 4),
            f"机器步骤 {len(machine)} 条，豁免 {len(EXEMPTIONS)} 条，比例过高",
        )

    def test_flow_covers_core_daily_commands(self):
        """每日动作里的核心命令必须真的被流程演练调用过。"""
        for cmd in ("preflight", "reconcile_inventory", "shadow_report",
                    "shadow_verdict", "inventory_check"):
            self.assertRegex(self.flow, rf"(?m)^\s*manage\s+{cmd}\b",
                             f"核心命令 {cmd} 没在流程演练里被执行")
