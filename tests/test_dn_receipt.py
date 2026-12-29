"""签收分类测试：把旧的 6 个分支压缩后的等价性验证。"""

import unittest

from domain.dn_receipt import classify_receipt


class ClassifyTest(unittest.TestCase):
    def test_exact(self):
        r = classify_receipt(10, 10, 0)
        self.assertEqual((r.more, r.shortage, r.kind), (0, 0, "exact"))

    def test_more(self):
        r = classify_receipt(10, 12, 0)
        self.assertEqual((r.more, r.shortage, r.kind), (2, 0, "more"))
        self.assertEqual(r.net, 2)

    def test_short(self):
        r = classify_receipt(10, 8, 0)
        self.assertEqual((r.more, r.shortage, r.kind), (0, 2, "short"))
        self.assertEqual(r.net, -2)

    def test_damage_is_quality_not_quantity(self):
        # 破损 3 件仍然"收到了"，数量上不算少收
        r = classify_receipt(10, 10, 3)
        self.assertEqual((r.shortage, r.more, r.kind), (0, 0, "exact"))
        self.assertEqual(r.damage, 3)

    def test_damage_with_shortage(self):
        r = classify_receipt(10, 7, 2)
        self.assertEqual((r.shortage, r.more), (3, 0))
        self.assertEqual(r.damage, 2)

    def test_damage_with_more(self):
        r = classify_receipt(10, 13, 1)
        self.assertEqual((r.more, r.shortage), (3, 0))

    def test_zero_intransit_zero_actual(self):
        r = classify_receipt(0, 0, 0)
        self.assertEqual(r.kind, "exact")

    def test_damage_exceeds_actual_rejected(self):
        with self.assertRaises(ValueError):
            classify_receipt(10, 5, 6)

    def test_negative_rejected(self):
        for args in ((-1, 5, 0), (5, -1, 0), (5, 5, -1)):
            with self.assertRaises(ValueError):
                classify_receipt(*args)

    def test_more_and_shortage_never_both_positive(self):
        for actual in range(0, 21):
            r = classify_receipt(10, actual, 0)
            self.assertFalse(r.more > 0 and r.shortage > 0, f"actual={actual}")
            self.assertEqual(r.actual - r.intransit, r.net)


if __name__ == "__main__":
    unittest.main()
