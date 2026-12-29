"""库内移库桶变化测试：16 种属性组合穷举 + 守恒 + 同属性不动。

穷举而不是挑几个例子，是因为旧实现正是"按组合写分支"漏了一份。
穷举能把"漏一个组合"变成红灯，而不是等现场发现某个组合下数字不对。
"""

import unittest

from stock.services.bin_move import BIN_PROPERTIES, BUCKET_OF, plan_bucket_move


class BinMoveTest(unittest.TestCase):
    def test_all_property_combinations_balance(self):
        checked = 0
        for src in BIN_PROPERTIES:
            for dst in BIN_PROPERTIES:
                move = plan_bucket_move(src, dst, 7)
                self.assertEqual(move.net, 0, f"{src}->{dst} 违反数量守恒")
                if src == dst:
                    self.assertEqual(move.deltas, {}, f"{src}->{dst} 同属性不该有变化")
                else:
                    self.assertEqual(move.deltas, {BUCKET_OF[src]: -7, BUCKET_OF[dst]: 7})
                checked += 1
        self.assertEqual(checked, 16)

    def test_specific_known_case(self):
        # 待检 -> 可用：放行场景，待检桶减、可用桶加
        move = plan_bucket_move("Inspection", "Normal", 3)
        self.assertEqual(move.deltas, {"inspect_stock": -3, "can_order_stock": 3})

    def test_damage_to_normal_is_visible_as_release(self):
        move = plan_bucket_move("Damage", "Normal", 2)
        self.assertEqual(move.deltas, {"damage_stock": -2, "can_order_stock": 2},
                         "不良转可用等同放行，必须有明确增量供审计")

    def test_same_property_noop(self):
        move = plan_bucket_move("Normal", "Normal", 5)
        self.assertTrue(move.is_noop)
        self.assertEqual(move.deltas, {})

    def test_unknown_property_rejected(self):
        with self.assertRaises(ValueError):
            plan_bucket_move("Frozen", "Normal", 1)

    def test_non_positive_qty_rejected(self):
        for qty in (0, -1):
            with self.assertRaises(ValueError):
                plan_bucket_move("Normal", "Inspection", qty)
