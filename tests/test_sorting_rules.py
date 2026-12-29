"""分拣规则的纯单元测试：四条分支 + 归并公式的不变量。

这些用例的期望值是**按原实现逐行推导**出来的，不是按新公式反推，
所以能证明"重构后行为不变"。
"""

import unittest

from domain.sorting import decide


class DecideTest(unittest.TestCase):
    def test_equal_quantity(self):
        d = decide(expected=5, actual=5, unit_cost=10.0, detail_cost=50.0)
        self.assertEqual((d.shortage, d.overage), (0, 0))
        self.assertEqual((d.pre_sort_delta, d.sorted_delta, d.goods_qty_delta), (-5, 5, 0))
        self.assertEqual(d.total_cost_delta, 0)
        self.assertEqual(d.new_detail_cost, 50.0)
        self.assertEqual(d.detail_status, 4)
        self.assertFalse(d.fully_short)

    def test_shortage(self):
        d = decide(expected=5, actual=3, unit_cost=10.0, detail_cost=50.0)
        self.assertEqual((d.shortage, d.overage), (2, 0))
        self.assertEqual((d.pre_sort_delta, d.sorted_delta, d.goods_qty_delta), (-5, 3, -2))
        self.assertEqual(d.total_cost_delta, -20.0)
        self.assertEqual(d.new_detail_cost, 30.0)   # 50 - 2*10
        self.assertEqual(d.detail_status, 4)

    def test_overage(self):
        d = decide(expected=5, actual=7, unit_cost=10.0, detail_cost=50.0)
        self.assertEqual((d.shortage, d.overage), (0, 2))
        self.assertEqual((d.pre_sort_delta, d.sorted_delta, d.goods_qty_delta), (-5, 7, 2))
        self.assertEqual(d.total_cost_delta, 20.0)
        self.assertEqual(d.new_detail_cost, 70.0)   # 50 + 2*10
        self.assertEqual(d.detail_status, 4)

    def test_full_shortage_sets_detail_cost_to_zero(self):
        # 历史行为：全缺时成本清零，而不是 50 - 5*10（两者数值相同，但语义不同）
        d = decide(expected=5, actual=0, unit_cost=10.0, detail_cost=50.0)
        self.assertEqual((d.shortage, d.overage), (5, 0))
        self.assertEqual((d.pre_sort_delta, d.sorted_delta, d.goods_qty_delta), (-5, 0, -5))
        self.assertEqual(d.total_cost_delta, -50.0)
        self.assertEqual(d.new_detail_cost, 0.0)
        self.assertEqual(d.detail_status, 5)
        self.assertTrue(d.fully_short)

    def test_full_shortage_differs_from_formula_when_detail_cost_was_edited(self):
        # 若明细成本已被改过，全缺仍是"清零"而非"减差值"——这是保留历史行为的证据
        d = decide(expected=5, actual=0, unit_cost=10.0, detail_cost=999.0)
        self.assertEqual(d.new_detail_cost, 0.0)
        self.assertEqual(d.total_cost_delta, -50.0)

    def test_negative_actual_rejected(self):
        with self.assertRaises(ValueError):
            decide(expected=5, actual=-1, unit_cost=1.0, detail_cost=1.0)

    def test_negative_expected_rejected(self):
        with self.assertRaises(ValueError):
            decide(expected=-1, actual=0, unit_cost=1.0, detail_cost=1.0)

    def test_bucket_invariants(self):
        """待分拣恒减期望、已分拣恒加实收，与缺口无关。"""
        for expected, actual in [(5, 5), (5, 0), (5, 3), (5, 9), (1, 0)]:
            d = decide(expected, actual, 3.0, float(expected * 3))
            self.assertEqual(d.pre_sort_delta, -expected)
            self.assertEqual(d.sorted_delta, actual)
            self.assertEqual(d.goods_qty_delta, d.overage - d.shortage)


if __name__ == "__main__":
    unittest.main()
