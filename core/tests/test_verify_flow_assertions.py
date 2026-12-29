"""守卫：verify_flow.sh 里每个 drill/manage 调用都要表态。

为什么值得一条结构测试：
原来 22 处调用有 11 处不看退出码，只靠 `has "...token"` 判断。
而命令**先打印结论、后失败**时，token 检查照样通过，脚本仍然报 PASS。
这类假绿灯在验收里最要命——它会让你以为跑过了。

所以要求：每个调用后面紧跟 `expect_ok` / `expect_fail`，或显式的 `[ "$RC" ... ]`。
不是风格问题，是"错了会不会被看见"的问题。
"""

import pathlib
import re

from django.test import TestCase

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "verify_flow.sh"
CALL = re.compile(r"^(drill|manage)\s")


class VerifyFlowAssertionsTest(TestCase):
    def test_every_call_declares_expectation(self):
        lines = SCRIPT.read_text(encoding="utf-8").splitlines()
        unguarded = []
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("#") or not CALL.match(stripped):
                continue
            # 只认紧跟的非空行：窗口放宽到 3 行时，下一条调用的断言会替它"作证"。
            nxt = ""
            for candidate in lines[i + 1:i + 4]:
                if candidate.strip():
                    nxt = candidate
                    break
            if ("expect_ok" in nxt or "expect_fail" in nxt or '"$RC"' in nxt):
                continue
            unguarded.append(f"{i + 1}: {stripped[:70]}")

        self.assertEqual(
            unguarded, [],
            "这些调用没有声明期望（既没有 expect_ok/expect_fail，也没检查 $RC）：\n"
            + "\n".join(unguarded)
            + "\n失败被 grep 文本掩盖时，验收会给出假绿灯。",
        )

    def test_helper_definitions_still_present(self):
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("expect_ok()", text)
        self.assertIn("expect_fail()", text)
