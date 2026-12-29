"""执行链守卫：脚本要么被验收调用，要么在索引里写清用途。

起因：`coverage.sh` / `probe_atomicity_axis.sh` / `probe_deadlock_rate.sh`
三个脚本没有任何地方引用、文档也没提——不是没用，而是没人知道它们存在。
另外 `acceptance.sh` 有 10 次 `step "` 调用，却标成 `N/9`（5a/5b 共用分母），
文档里也跟着写"9 步"。数字对不上不是大事，但会让"第 5 步是什么"对不上号。

三条检查：
1. 每个 scripts/*.sh 要么被 acceptance.sh 调用，要么出现在 scripts/README.md 里；
2. README 里提到的脚本必须真实存在；
3. acceptance 的步骤标注自洽：分母 == 实际调用数，编号连续 1..N。
"""

import pathlib
import re

from django.test import TestCase

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
ACCEPTANCE = SCRIPTS / "acceptance.sh"
README = SCRIPTS / "README.md"

STEP_LABEL = re.compile(r'^step\s+"(\d+)/(\d+)\s', re.M)


class ScriptsIndexTest(TestCase):
    def setUp(self):
        self.acceptance = ACCEPTANCE.read_text(encoding="utf-8")
        self.readme = README.read_text(encoding="utf-8")
        self.files = sorted(p.name for p in SCRIPTS.glob("*.sh"))

    def test_every_script_is_called_or_documented(self):
        orphans = []
        for name in self.files:
            if name == "acceptance.sh":
                continue
            called = name in self.acceptance
            documented = f"`{name}`" in self.readme
            if not (called or documented):
                orphans.append(name)
        self.assertEqual(
            orphans, [],
            "这些脚本既没被 acceptance.sh 调用，也没写进 scripts/README.md："
            + ", ".join(orphans),
        )

    def test_readme_does_not_point_to_missing_scripts(self):
        mentioned = set(re.findall(r"`([a-z_]+\.sh)`", self.readme))
        missing = sorted(m for m in mentioned if m not in self.files)
        self.assertEqual(missing, [], "scripts/README.md 提到了不存在的脚本：" + ", ".join(missing))

    def test_acceptance_step_labels_are_consistent(self):
        calls = re.findall(r'^step\s+"', self.acceptance, re.M)
        labels = STEP_LABEL.findall(self.acceptance)

        self.assertTrue(labels, "acceptance.sh 里没有 step 标注？")
        denominators = {int(d) for _n, d in labels}
        self.assertEqual(
            denominators, {len(calls)},
            f"标注分母 {denominators} 与实际调用数 {len(calls)} 不一致",
        )

        numbers = sorted(int(n) for n, _d in labels)
        self.assertEqual(
            numbers, list(range(1, len(calls) + 1)),
            f"步骤编号不连续：{numbers}",
        )
