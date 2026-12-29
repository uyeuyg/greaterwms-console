"""状态机测试：以"矩阵穷举"为主，而不是抽样几个用例。

任何一条分支被删掉或写错，这里都会红。
"""

import unittest

from domain.documents import (
    ASN_EVENTS,
    ASN_TRANSITIONS,
    DN_EVENTS,
    DN_TRANSITIONS,
    AsnState,
    DnState,
    DocType,
)
from domain.errors import IllegalTransition
from domain.machine import ASN_MACHINE, DN_MACHINE, MACHINES, DocumentMachine, TransitionTable


class MatrixTest(unittest.TestCase):
    """对 (状态 × 事件) 全组合逐一断言：表内通过、表外必拒。"""

    def _check(self, machine: DocumentMachine, transitions) -> None:
        table = machine.table
        checked = 0
        for state in table.states:
            for event in table.events:
                expected = transitions.get((state, event))
                if expected is None:
                    with self.assertRaises(IllegalTransition, msg=f"{state.key}/{event}"):
                        machine.apply(state, event)
                    self.assertFalse(machine.can(state, event))
                else:
                    self.assertTrue(machine.can(state, event))
                    self.assertIs(machine.apply(state, event), expected)
                    checked += 1
        self.assertEqual(checked, len(transitions), "迁移表条数与矩阵通过数不一致")

    def test_asn_matrix_exhaustive(self):
        self._check(ASN_MACHINE, ASN_TRANSITIONS)

    def test_dn_matrix_exhaustive(self):
        self._check(DN_MACHINE, DN_TRANSITIONS)

    def test_matrix_size_is_expected(self):
        self.assertEqual(len(ASN_TRANSITIONS), 6)
        self.assertEqual(len(DN_TRANSITIONS), 9)


class GoldenTest(unittest.TestCase):
    """黄金表：把业务意图钉死在测试里。

    MatrixTest 拿迁移表本身当预期，属于自证；本表是独立写死的一份，
    任何语义漂移（多加一条合法迁移、改一个目标）都会在这里红。
    修改业务规则时，必须同时改这里——这是**有意的摩擦**。
    """

    EXPECTED_ASN = {
        ("draft", "confirm"): "confirmed",
        ("confirmed", "arrive"): "arrived",
        ("arrived", "sort"): "sorted",
        ("sorted", "putaway"): "closed",
        ("draft", "cancel"): "cancelled",
        ("confirmed", "cancel"): "cancelled",
    }

    EXPECTED_DN = {
        ("pre_order", "release"): "allocated",
        ("allocated", "start_pick"): "picking",
        ("picking", "confirm_pick"): "picked",
        ("picked", "ship"): "shipped",
        ("shipped", "close"): "closed",
        ("pre_order", "cancel"): "cancelled",
        ("allocated", "cancel"): "cancelled",
        ("picking", "cancel"): "cancelled",
        ("picked", "cancel"): "cancelled",
    }

    def _actual(self, transitions):
        return {(s.key, e): t.key for (s, e), t in transitions.items()}

    def test_asn_matches_golden(self):
        self.assertEqual(self._actual(ASN_TRANSITIONS), self.EXPECTED_ASN)

    def test_dn_matches_golden(self):
        self.assertEqual(self._actual(DN_TRANSITIONS), self.EXPECTED_DN)


class FlowTest(unittest.TestCase):
    def test_asn_happy_path_keeps_legacy_codes(self):
        s = ASN_MACHINE.initial
        self.assertEqual(ASN_MACHINE.code_of(s), 1)
        for event, code in [("confirm", 2), ("arrive", 3), ("sort", 4), ("putaway", 5)]:
            s = ASN_MACHINE.apply(s, event)
            self.assertEqual(ASN_MACHINE.code_of(s), code, f"事件 {event} 后状态码不对")

    def test_dn_happy_path_keeps_legacy_codes(self):
        s = DN_MACHINE.initial
        self.assertEqual(DN_MACHINE.code_of(s), 1)
        for event, code in [
            ("release", 2), ("start_pick", 3), ("confirm_pick", 4), ("ship", 5), ("close", 6),
        ]:
            s = DN_MACHINE.apply(s, event)
            self.assertEqual(DN_MACHINE.code_of(s), code)

    def test_duplicate_event_is_rejected(self):
        s = ASN_MACHINE.apply(ASN_MACHINE.initial, "confirm")
        with self.assertRaises(IllegalTransition):
            ASN_MACHINE.apply(s, "confirm")
        s2 = DN_MACHINE.apply(DN_MACHINE.initial, "release")
        with self.assertRaises(IllegalTransition):
            DN_MACHINE.apply(s2, "release")

    def test_terminal_states_accept_nothing(self):
        for machine in (ASN_MACHINE, DN_MACHINE):
            for event in machine.table.events:
                with self.assertRaises(IllegalTransition):
                    machine.apply(self._terminal(machine), event)

    def _terminal(self, machine):
        closed = [s for s in machine.table.states if s.key == "closed"][0]
        self.assertTrue(machine.is_terminal(closed))
        return closed

    def test_cancel_blocked_after_goods_moved(self):
        # ASN：到货后不允许取消，货已在场，只能走差异/退货
        arrived = ASN_MACHINE.apply(ASN_MACHINE.apply(ASN_MACHINE.initial, "confirm"), "arrive")
        self.assertFalse(ASN_MACHINE.can(arrived, "cancel"))

    def test_dn_cancel_allowed_while_picking_but_not_after_shipped(self):
        """出库侧规则（2026-12-12 修订）：

        原先"开始拣货后不可取消"，但已拣货物可以退回原库位（可逆），
        强行不可取消只会逼着把货发出去。现允许 3/4 取消，5（已发运）仍禁止——
        货已离开仓库，只能走退货单。
        """
        picking = DN_MACHINE.apply(
            DN_MACHINE.apply(DN_MACHINE.initial, "release"), "start_pick"
        )
        self.assertTrue(DN_MACHINE.can(picking, "cancel"))

        picked = DN_MACHINE.apply(picking, "confirm_pick")
        self.assertTrue(DN_MACHINE.can(picked, "cancel"))

        shipped = DN_MACHINE.apply(picked, "ship")
        self.assertFalse(DN_MACHINE.can(shipped, "cancel"), "已发运不得取消")

    def test_cancel_allowed_before_goods_moved(self):
        self.assertTrue(ASN_MACHINE.can(AsnState.DRAFT, "cancel"))
        self.assertTrue(ASN_MACHINE.can(AsnState.CONFIRMED, "cancel"))
        self.assertTrue(DN_MACHINE.can(DnState.PRE_ORDER, "cancel"))
        self.assertTrue(DN_MACHINE.can(DnState.ALLOCATED, "cancel"))

    def test_legacy_code_lookup_roundtrip(self):
        for machine, codes in ((ASN_MACHINE, [1, 2, 3, 4, 5, 9]), (DN_MACHINE, [1, 2, 3, 4, 5, 6, 9])):
            for code in codes:
                state = machine.state_from_code(code)
                self.assertEqual(machine.code_of(state), code)
            with self.assertRaises(ValueError):
                machine.state_from_code(99)


class TableValidationTest(unittest.TestCase):
    """迁移表拼错要在构造时炸，不能等到线上走不通。"""

    def _build(self, transitions, events=ASN_EVENTS):
        return TransitionTable(DocType.ASN, AsnState.DRAFT, AsnState, events, transitions)

    def test_unknown_source_state(self):
        with self.assertRaisesRegex(ValueError, "迁移源状态未知"):
            self._build({(DnState.CLOSED, "confirm"): AsnState.CONFIRMED})
            # 其余事件未使用也会报错，但源状态检查先触发，断言只要命中该规则

    def test_undeclared_event(self):
        with self.assertRaisesRegex(ValueError, "迁移事件未声明"):
            self._build({(AsnState.DRAFT, "teleport"): AsnState.CONFIRMED})

    def test_unknown_target(self):
        with self.assertRaisesRegex(ValueError, "迁移目标状态未知"):
            self._build({(AsnState.DRAFT, "confirm"): DnState.CLOSED})

    def test_self_loop_rejected(self):
        with self.assertRaisesRegex(ValueError, "自环"):
            self._build({(AsnState.DRAFT, "confirm"): AsnState.DRAFT})

    def test_unused_event_rejected(self):
        with self.assertRaisesRegex(ValueError, "从未被使用"):
            self._build({(AsnState.DRAFT, "confirm"): AsnState.CONFIRMED})

    def test_orphan_state_rejected(self):
        # 覆盖到 sorted 但没有 putaway，CLOSED 永远到不了 -> 结构性缺陷
        events = frozenset({"confirm", "arrive", "sort", "cancel"})
        with self.assertRaisesRegex(ValueError, "无法到达"):
            self._build(
                {
                    (AsnState.DRAFT, "confirm"): AsnState.CONFIRMED,
                    (AsnState.CONFIRMED, "arrive"): AsnState.ARRIVED,
                    (AsnState.ARRIVED, "sort"): AsnState.SORTED,
                    (AsnState.DRAFT, "cancel"): AsnState.CANCELLED,
                },
                events=events,
            )

    def test_empty_table_rejected(self):
        with self.assertRaisesRegex(ValueError, "迁移表为空"):
            self._build({}, events=frozenset())


class ImmutabilityTest(unittest.TestCase):
    def test_transition_table_read_only(self):
        with self.assertRaises(TypeError):
            ASN_TRANSITIONS[(AsnState.DRAFT, "confirm")] = AsnState.CLOSED

    def test_machines_registry_complete(self):
        self.assertEqual(set(MACHINES), {DocType.ASN, DocType.DN})

    def test_all_declared_events_used(self):
        for machine in (ASN_MACHINE, DN_MACHINE):
            used = {e for (_, e) in machine.table.transitions}
            self.assertEqual(used, set(machine.table.events))


if __name__ == "__main__":
    unittest.main()
