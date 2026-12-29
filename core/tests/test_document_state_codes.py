"""单据状态整数码的一致性守卫。

风险点：领域层把"旧系统整数码"放在枚举里（`AsnState.SORTED.legacy_code == 4`），
而视图/服务里仍有 `dn_status == 4` 这类字面量比较。一旦两边对不上，
代码不会报错——只是某条分支永远不命中，业务上表现为"某类单据无法继续流转"。

本测试做三件事：
1. 同一枚举内整数码不重复（否则两种状态无法区分）；
2. 枚举的"起始状态码"与模型字段默认值一致；
3. 扫描 asn / dn 的代码，所有 `*_status` 比较里的字面量都必须是已声明过的码。
"""

import pathlib
import re
import unittest

from asn.models import AsnListModel
from dn.models import DnListModel

from domain.documents import ASN_TRANSITIONS, DN_TRANSITIONS, AsnState, DnState

ROOT = pathlib.Path(__file__).resolve().parents[2]

SCAN_DIRS = ("asn", "dn", "stock", "inventory", "cyclecount", "scanner")

# 扫描下限：低于这个数说明正则或目录失效，测试等于空转
MIN_LITERALS = 10


def _codes(enum_cls) -> list[int]:
    return [m.legacy_code for m in enum_cls]


def _sources():
    for d in SCAN_DIRS:
        for path in (ROOT / d).rglob("*.py"):
            if "tests" in path.parts or "migrations" in path.parts:
                continue
            yield path


class StateCodeConsistencyTest(unittest.TestCase):
    def test_codes_are_unique(self):
        for enum_cls in (AsnState, DnState):
            codes = _codes(enum_cls)
            self.assertEqual(len(codes), len(set(codes)),
                             f"{enum_cls.__name__} 整数码重复: {codes}")

    def test_initial_code_matches_model_default(self):
        asn_default = AsnListModel._meta.get_field("asn_status").default
        dn_default = DnListModel._meta.get_field("dn_status").default
        self.assertIn(asn_default, _codes(AsnState),
                      f"asn_status 默认值 {asn_default} 不是已声明状态码")
        self.assertIn(dn_default, _codes(DnState),
                      f"dn_status 默认值 {dn_default} 不是已声明状态码")

    def test_transition_targets_are_declared_states(self):
        for table in (ASN_TRANSITIONS, DN_TRANSITIONS):
            for target in table.values():
                self.assertIn(target, list(AsnState) + list(DnState))

    def test_no_undeclared_status_literals(self):
        """代码里出现的 status 字面量必须在枚举里存在。

        覆盖 ==、!=、= (filter 关键字)、in (…) 四种写法——只抓 == 会漏掉最常见的那两种。
        """
        declared = set(_codes(AsnState)) | set(_codes(DnState))
        # 前置：先断言正则真的匹配到了东西，否则后面的"零违规"毫无意义
        matched = self._scan_literals()
        self.assertGreaterEqual(
            len(matched), MIN_LITERALS,
            f"只匹配到 {len(matched)} 处状态字面量，正则可能失效（预期至少 {MIN_LITERALS} 处）",
        )

        offenders = [
            f"{where} -> {line}"
            for code, where, line in matched
            if code not in declared
        ]
        self.assertEqual(offenders, [],
                         "以下状态码未在 domain/documents.py 声明：\n" + "\n".join(offenders))

    def _scan_literals(self):
        """返回 [(code, 位置, 源码行)]。"""
        pattern = re.compile(
            r"\b(?:dn_status|asn_status)\s*(?:==|!=|=|in)\s*\(?([0-9][0-9,\s]*)\)?"
        )
        rows = []
        for path in _sources():
            text = path.read_text(encoding="utf-8", errors="ignore")
            for lineno, line in enumerate(text.splitlines(), 1):
                if line.lstrip().startswith("#"):
                    continue
                for m in pattern.finditer(line):
                    for raw in re.findall(r"\d+", m.group(1)):
                        rows.append((int(raw), f"{path.relative_to(ROOT)}:{lineno}",
                                     line.strip()[:60]))
        return rows
