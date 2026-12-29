"""上架策略链的纯单元测试：每一步的命中条件、优先级、以及兜底。

重点验证"顺序"这件事——同样的候选集，只要顺序错，就会把货放进拣货面
或反复拆托。所以每个用例都在断言**命中哪一步**，而不只是"选出了某个库位"。
"""

import unittest

from domain.putaway import BinCandidate, Decision, PutawayRequest, PutawayStep, choose
from domain.stock import BusinessState, QualityState

G = QualityState.GOOD
F = BusinessState.FREE


def cand(bin_id, **kw):
    base = dict(
        bin_id=bin_id, quality=G, business=F, empty=False,
        zone_id=1, capacity=100, current_qty=0, same_sku_qty=0, distance_rank=10,
    )
    base.update(kw)
    return BinCandidate(**base)


def req(**kw):
    base = dict(sku_id=100, qty=10, quality=G, business=F, zone_id=1)
    base.update(kw)
    return PutawayRequest(**base)


class OrderTest(unittest.TestCase):
    def test_cross_dock_wins_when_needed(self):
        staging = cand(1, is_staging=True, is_virtual=True)
        empty_in_zone = cand(2, empty=True)
        d = choose([staging, empty_in_zone], req(needs_cross_dock=True))
        self.assertEqual(d.step, PutawayStep.CROSS_DOCK)
        self.assertEqual(d.bin_id, 1)

    def test_pick_face_beats_merge(self):
        pick = cand(1, is_pick_face=True, empty=True)
        merge = cand(2, same_sku_qty=5)
        d = choose([pick, merge], req())
        self.assertEqual(d.step, PutawayStep.PICK_FACE)
        self.assertEqual(d.bin_id, 1)

    def test_merge_beats_empty(self):
        merge = cand(1, same_sku_qty=5, distance_rank=50)
        empty = cand(2, empty=True, distance_rank=1)
        d = choose([empty, merge], req())
        self.assertEqual(d.step, PutawayStep.MERGE, "合并优先于开新空位（少占库位）")
        self.assertEqual(d.bin_id, 1)

    def test_empty_in_zone_beats_other_zone(self):
        in_zone = cand(1, empty=True, zone_id=1, distance_rank=50)
        other_zone = cand(2, empty=True, zone_id=9, distance_rank=1)
        d = choose([other_zone, in_zone], req(zone_id=1))
        self.assertEqual(d.step, PutawayStep.EMPTY_IN_ZONE)
        self.assertEqual(d.bin_id, 1)

    def test_fallback_to_any_compatible_empty(self):
        d = choose([cand(2, empty=True, zone_id=9)], req(zone_id=1))
        self.assertEqual(d.step, PutawayStep.EMPTY_COMPATIBLE)
        self.assertEqual(d.bin_id, 2)

    def test_hold_when_nothing_usable(self):
        d = choose([cand(1, current_qty=100, capacity=100)], req())
        self.assertEqual(d.step, PutawayStep.HOLD)
        self.assertIsNone(d.bin_id)
        self.assertTrue(d.needs_manual)

    def test_no_candidates_at_all(self):
        d = choose([], req())
        self.assertEqual(d.step, PutawayStep.HOLD)
        self.assertTrue(d.reasons)


class ConstraintTest(unittest.TestCase):
    def test_capacity_respected(self):
        full = cand(1, empty=True, capacity=10, current_qty=5)
        roomy = cand(2, empty=True, capacity=100, current_qty=0, distance_rank=20)
        d = choose([full, roomy], req(qty=10))
        self.assertEqual(d.bin_id, 2)

    def test_unknown_capacity_is_allowed_but_reported(self):
        c = cand(1, empty=True, capacity=None)
        d = choose([c], req())
        self.assertEqual(d.bin_id, 1)
        self.assertTrue(any("容量未知" in r for r in d.reasons), d.reasons)

    def test_quality_mismatch_is_excluded(self):
        qc_bin = cand(1, empty=True, quality=QualityState.QC)
        d = choose([qc_bin], req(quality=G))
        self.assertEqual(d.step, PutawayStep.HOLD, "待检位不能收合格品")

    def test_hold_bin_is_never_auto_selected(self):
        hold_bin = cand(1, empty=True, is_hold=True)
        d = choose([hold_bin], req())
        self.assertEqual(d.step, PutawayStep.HOLD)
        self.assertIsNone(d.bin_id)

    def test_virtual_bin_excluded_from_usable(self):
        virtual = cand(1, empty=True, is_virtual=True)
        d = choose([virtual], req())
        self.assertEqual(d.step, PutawayStep.HOLD)

    def test_staging_bin_never_used_for_regular_putaway(self):
        """暂存位是"上架的起点"，不能当终点，否则等于原地搬运。"""
        staging = cand(1, empty=True, is_staging=True)
        d = choose([staging], req(needs_cross_dock=False))
        self.assertEqual(d.step, PutawayStep.HOLD)
        self.assertIsNone(d.bin_id)

    def test_deterministic_tie_break(self):
        a = cand(5, empty=True, distance_rank=10)
        b = cand(3, empty=True, distance_rank=10)
        first = choose([a, b], req())
        second = choose([b, a], req())
        self.assertEqual(first.bin_id, second.bin_id)
        self.assertEqual(first.bin_id, 3, "同距离按 bin_id 升序，保证结果可复现")

    def test_qty_must_be_positive(self):
        with self.assertRaises(ValueError):
            req(qty=0)


class ReasonTest(unittest.TestCase):
    """每一步被跳过时都要留下原因，否则线上只会看到'Hold'而不知道为什么。"""

    def test_skip_reasons_are_recorded(self):
        d = choose([cand(1, empty=False, same_sku_qty=0)],
                   req(needs_cross_dock=True, zone_id=1))
        self.assertEqual(d.step, PutawayStep.HOLD)
        joined = " | ".join(d.reasons)
        self.assertIn("越库", joined)

    def test_decision_is_immutable(self):
        d = choose([cand(1, empty=True)], req())
        self.assertIsInstance(d, Decision)
        with self.assertRaises(Exception):
            d.bin_id = 99  # type: ignore[misc]


if __name__ == "__main__":
    unittest.main()
