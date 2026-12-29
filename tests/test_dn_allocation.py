"""分配规划测试：顺序取货、跨库位拆分、欠货判定、以及"不重复占用"。

断言的重点是**具体到哪个库位取多少**，而不是"总数对"。
总数对但库位错，现场照样白跑。
"""

import unittest

from domain.dn_allocation import BinStock, plan_line


class PlanLineTest(unittest.TestCase):
    def test_exact_cover_single_bin(self):
        plan = plan_line("G1", 10, [BinStock("A-01", on_hand=10)])
        self.assertEqual([(p.bin_name, p.qty) for p in plan.picks], [("A-01", 10)])
        self.assertEqual(plan.backorder_qty, 0)

    def test_partial_with_backorder(self):
        plan = plan_line("G1", 10, [BinStock("A-01", on_hand=4)])
        self.assertEqual([(p.bin_name, p.qty) for p in plan.picks], [("A-01", 4)])
        self.assertEqual(plan.backorder_qty, 6)

    def test_split_across_bins_in_order(self):
        plan = plan_line("G1", 10, [
            BinStock("A-02", on_hand=5, order=2),
            BinStock("A-01", on_hand=3, order=1),
            BinStock("A-03", on_hand=7, order=3),
        ])
        self.assertEqual(
            [(p.bin_name, p.qty) for p in plan.picks],
            [("A-01", 3), ("A-02", 5), ("A-03", 2)],
            "必须按 order 依次取，不能跳库位",
        )
        self.assertEqual(plan.backorder_qty, 0)

    def test_already_picked_qty_not_double_counted(self):
        plan = plan_line("G1", 10, [BinStock("A-01", on_hand=10, picked=6)])
        self.assertEqual(plan.picked_qty, 4)
        self.assertEqual(plan.backorder_qty, 6)

    def test_fully_reserved_bin_skipped(self):
        plan = plan_line("G1", 5, [
            BinStock("A-01", on_hand=5, picked=5, order=1),
            BinStock("A-02", on_hand=5, order=2),
        ])
        self.assertEqual([(p.bin_name, p.qty) for p in plan.picks], [("A-02", 5)])

    def test_no_stock_at_all(self):
        plan = plan_line("G1", 3, [])
        self.assertEqual(plan.picks, ())
        self.assertEqual(plan.backorder_qty, 3)

    def test_negative_on_hand_does_not_produce_negative_pick(self):
        plan = plan_line("G1", 3, [BinStock("A-01", on_hand=-2)])
        self.assertEqual(plan.picks, ())
        self.assertEqual(plan.backorder_qty, 3)

    def test_zero_request_rejected(self):
        with self.assertRaises(ValueError):
            plan_line("G1", 0, [BinStock("A-01", on_hand=5)])

    def test_deterministic_for_same_order(self):
        bins = [BinStock("A-02", 5, order=1), BinStock("A-01", 5, order=1)]
        first = plan_line("G1", 6, bins)
        second = plan_line("G1", 6, list(reversed(bins)))
        self.assertEqual(first.picks, second.picks, "同 order 时必须按库位名排序，结果可复现")
        self.assertEqual(first.picks[0].bin_name, "A-01")


if __name__ == "__main__":
    unittest.main()
