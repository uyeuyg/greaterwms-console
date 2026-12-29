"""上架推荐的装配层测试：库位属性映射、账本为准的空位判断、容量与状态约束。"""

from django.test import TestCase

from binset.models import ListModel as BinModel
from domain.putaway import PutawayStep
from domain.stock import BusinessState, QualityState
from inventory.models import StockBalance
from inventory.services.putaway import bin_state, suggest_putaway

TENANT = "tenant-a"
WH = 1
SKU = 100


def make_bin(name, prop="Normal", **kw):
    base = dict(bin_name=name, bin_size="", bin_property=prop, creater="t", openid=TENANT,
                bar_code="")
    base.update(kw)
    return BinModel.objects.create(**base)


def put_stock(bin_id, qty, quality=QualityState.GOOD, business=BusinessState.FREE, sku=SKU):
    StockBalance.objects.create(
        tenant_id=TENANT, warehouse_id=WH, bin_id=bin_id, sku_id=sku, batch_id=None,
        quality_state=quality.value, business_state=business.value, qty=qty,
    )


class BinStateTest(TestCase):
    def test_known_properties(self):
        self.assertEqual(bin_state("Normal"), (QualityState.GOOD, BusinessState.FREE))
        self.assertEqual(bin_state("Inspection"), (QualityState.QC, BusinessState.HOLD))
        self.assertEqual(bin_state("Holding"), (QualityState.GOOD, BusinessState.HOLD))
        self.assertEqual(bin_state("Damage"), (QualityState.REJECT, BusinessState.HOLD))

    def test_unknown_property_is_conservative_hold(self):
        quality, business = bin_state("Whatever")
        self.assertEqual(business, BusinessState.HOLD, "未知属性不得当作可用位")


class SuggestTest(TestCase):
    def _suggest(self, **kw):
        base = dict(tenant_id=TENANT, warehouse_id=WH, sku_id=SKU, qty=10)
        base.update(kw)
        return suggest_putaway(**base)

    def test_empty_normal_bin_in_zone(self):
        b = make_bin("A-01", zone_id=1, distance_rank=5)
        d = self._suggest(zone_id=1)
        self.assertEqual(d.step, PutawayStep.EMPTY_IN_ZONE)
        self.assertEqual(d.bin_id, b.id)

    def test_pick_face_preferred(self):
        pick = make_bin("P-01", is_pick_face=True, distance_rank=50)
        make_bin("A-01", zone_id=1, distance_rank=1)
        d = self._suggest()
        self.assertEqual(d.step, PutawayStep.PICK_FACE)
        self.assertEqual(d.bin_id, pick.id)

    def test_merge_when_same_sku_present(self):
        b = make_bin("A-02", capacity=100)
        put_stock(b.id, qty=5)
        empty = make_bin("A-03", capacity=100, distance_rank=0)
        d = self._suggest(qty=10)
        self.assertEqual(d.step, PutawayStep.MERGE)
        self.assertEqual(d.bin_id, b.id)
        self.assertNotEqual(d.bin_id, empty.id)

    def test_staging_used_only_when_cross_dock_needed(self):
        staging = make_bin("STG-01", is_staging=True)
        d1 = self._suggest(needs_cross_dock=True)
        self.assertEqual(d1.step, PutawayStep.CROSS_DOCK)
        self.assertEqual(d1.bin_id, staging.id)

        d2 = self._suggest(needs_cross_dock=False)
        self.assertNotEqual(d2.step, PutawayStep.CROSS_DOCK)

    def test_holding_bin_not_chosen_for_free_goods(self):
        make_bin("H-01", prop="Holding")
        d = self._suggest()
        self.assertEqual(d.step, PutawayStep.HOLD)
        self.assertIsNone(d.bin_id)

    def test_qc_goods_can_go_to_inspection_bin(self):
        insp = make_bin("I-01", prop="Inspection")
        d = self._suggest(quality=QualityState.QC, business=BusinessState.HOLD)
        self.assertEqual(d.bin_id, insp.id)

    def test_capacity_enforced_when_known(self):
        full = make_bin("A-01", capacity=10, distance_rank=1)
        put_stock(full.id, qty=10)
        roomy = make_bin("A-02", capacity=100, distance_rank=9)
        d = self._suggest(qty=5)
        self.assertEqual(d.bin_id, roomy.id)

    def test_ledger_wins_over_empty_label(self):
        b = make_bin("A-01", empty_label=True)   # 旧字段说"空"
        put_stock(b.id, qty=3)                   # 账本说"有货"
        d = self._suggest(qty=1)
        self.assertEqual(d.step, PutawayStep.MERGE, "有货的库位只能按合并处理，不能当空位")
        self.assertEqual(d.bin_id, b.id)

    def test_no_bins_returns_manual(self):
        d = self._suggest()
        self.assertTrue(d.needs_manual)

    def test_unknown_capacity_reported(self):
        make_bin("A-01", capacity=None)
        d = self._suggest()
        self.assertIsNotNone(d.bin_id)
        self.assertTrue(any("容量未知" in r for r in d.reasons), d.reasons)
