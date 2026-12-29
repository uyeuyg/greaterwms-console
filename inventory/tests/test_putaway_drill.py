"""上架自动推荐：真实库位形态下的演练。

做法：先把世界固定成基线（**禁用拣货面**、其余库位可用），每个用例只改一个变量。
这样失败必然指向那条规则，而不是"某个我没注意到的库位抢了先"。

基线里的库位不是摆设，每个都有用途：
- P-01 拣货面（容量 100）：验证补货优先
- A-01 / A-02 本区空位：验证距离优先
- A-03 窄容量位（5）：验证容量约束
- B-01 外区空位：验证本区无位时的退让
- H-01 冻结位 / I-01 待检位：验证状态隔离
- __STAGE_SORTED__ 暂存位：验证"起点不是终点"
"""

from django.test import TestCase

from binset.models import ListModel as BinModel
from domain.putaway import PutawayStep
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.putaway import suggest_putaway

TENANT = "tenant-drill"
WH = 1
ZONE_A = 1
ZONE_B = 2
SKU = 100
SKU2 = 200


class PutawayStrategyDrill(TestCase):
    def setUp(self):
        GoodsModel.objects.create(
            id=SKU, goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        GoodsModel.objects.create(
            id=SKU2, goods_code="G2", goods_desc="螺母", openid=TENANT, creater="t", bar_code="",
        )

        def mk(name, prop="Normal", zone=ZONE_A, capacity=None, pick_face=False,
               staging=False, dist=0):
            return BinModel.objects.create(
                bin_name=name, bin_size="M", bin_property=prop, creater="t",
                openid=TENANT, bar_code="", zone_id=zone, capacity=capacity,
                is_pick_face=pick_face, is_staging=staging, distance_rank=dist,
            )

        self.pick_face = mk("P-01", pick_face=True, capacity=100, dist=1)
        self.zone_a_empty = mk("A-01", dist=2)
        self.zone_a_empty2 = mk("A-02", dist=3)
        self.tight = mk("A-03", capacity=5, dist=4)
        self.zone_b_empty = mk("B-01", zone=ZONE_B, dist=9)
        self.frozen = mk("H-01", prop="Holding", dist=0)
        self.inspect = mk("I-01", prop="Inspection", dist=0)
        self.staging = mk("__STAGE_SORTED__", staging=True, dist=0)

        # 基线：拣货面停用（容量 0），让常规链路从"合并/空位"开始
        self._disable_pick_face()

    # ---------- 世界控制 ----------
    def _disable_pick_face(self):
        BinModel.objects.filter(pk=self.pick_face.pk).update(capacity=0)

    def _enable_pick_face(self, capacity=100, used=0):
        BinModel.objects.filter(pk=self.pick_face.pk).update(capacity=capacity)
        if used:
            self._stock(self.pick_face, used)

    def _block(self, *bins):
        BinModel.objects.filter(pk__in=[b.pk for b in bins]).update(bin_property="Holding")

    def _stock(self, bin_obj, qty, sku=SKU, quality="GOOD", business="FREE"):
        row = StockBalance.objects.filter(
            tenant_id=TENANT, bin_id=bin_obj.id, sku_id=sku,
            quality_state=quality, business_state=business,
        ).first()
        if row is None:
            return StockBalance.objects.create(
                tenant_id=TENANT, warehouse_id=WH, bin_id=bin_obj.id, sku_id=sku,
                batch_id=None, quality_state=quality, business_state=business, qty=qty,
            )
        row.qty += qty
        row.save(update_fields=["qty"])
        return row

    def _suggest(self, qty=5, sku=SKU, **kw):
        return suggest_putaway(
            tenant_id=TENANT, warehouse_id=WH, sku_id=sku, qty=qty, **kw,
        )

    # ---------- 规则 ----------
    def test_pick_face_first_when_capacity_allows(self):
        self._enable_pick_face(capacity=100)
        d = self._suggest(qty=10)
        self.assertEqual(d.step, PutawayStep.PICK_FACE)
        self.assertEqual(d.bin_id, self.pick_face.id)

    def test_pick_face_skipped_when_capacity_insufficient(self):
        self._enable_pick_face(capacity=100, used=95)   # 只剩 5 个位
        d = self._suggest(qty=10)
        self.assertNotEqual(d.bin_id, self.pick_face.id)
        self.assertEqual(d.step, PutawayStep.EMPTY_IN_ZONE)
        self.assertEqual(d.bin_id, self.zone_a_empty.id)

    def test_merge_same_sku_before_new_bin(self):
        self._stock(self.zone_a_empty, 3, sku=SKU)
        d = self._suggest(qty=5)
        self.assertEqual(d.step, PutawayStep.MERGE)
        self.assertEqual(d.bin_id, self.zone_a_empty.id, "同 SKU 应合并，不开新位")

    def test_different_sku_does_not_merge(self):
        self._stock(self.zone_a_empty, 5, sku=SKU2)
        d = self._suggest(qty=5, sku=SKU)
        self.assertNotEqual(d.bin_id, self.zone_a_empty.id, "不同 SKU 不得混进同一位")
        self.assertEqual(d.bin_id, self.zone_a_empty2.id, "应选距离次近的空位")

    def test_nearest_empty_wins(self):
        d = self._suggest(qty=5)
        self.assertEqual(d.bin_id, self.zone_a_empty.id, "A-01 距离最近")

    def test_zone_affinity(self):
        self.assertEqual(self._suggest(qty=5, zone_id=ZONE_A).bin_id, self.zone_a_empty.id)
        self.assertEqual(self._suggest(qty=5, zone_id=ZONE_B).bin_id, self.zone_b_empty.id)

    def test_frozen_and_inspection_bins_never_chosen(self):
        self._block(self.zone_a_empty, self.zone_a_empty2, self.tight)
        d = self._suggest(qty=5)
        self.assertEqual(d.bin_id, self.zone_b_empty.id)
        self.assertNotIn(d.bin_id, [self.frozen.id, self.inspect.id])

    def test_staging_never_selected(self):
        self._block(self.zone_a_empty, self.zone_a_empty2, self.tight, self.zone_b_empty)
        d = self._suggest(qty=5)
        self.assertNotEqual(d.bin_id, self.staging.id)
        self.assertTrue(d.needs_manual)

    def test_all_full_falls_back_to_manual_with_reason(self):
        # 必须用**别的 SKU** 占满：容量未知时同 SKU 仍可合并，那是正确行为
        for b in (self.zone_a_empty, self.zone_a_empty2, self.zone_b_empty):
            self._stock(b, 5, sku=SKU2)
        self._stock(self.tight, 5, sku=SKU2)   # A-03 容量 5，占满
        d = self._suggest(qty=1)
        self.assertTrue(d.needs_manual)
        self.assertEqual(d.step, PutawayStep.HOLD)
        self.assertTrue(d.reasons, "拒绝时必须给出原因，不能静默")

    def test_capacity_limit_respected(self):
        self._block(self.zone_a_empty, self.zone_a_empty2)
        d = self._suggest(qty=6)            # A-03 容量 5，装不下 6
        self.assertNotEqual(d.bin_id, self.tight.id)
        self.assertEqual(d.bin_id, self.zone_b_empty.id)

    def test_deterministic(self):
        self.assertEqual(self._suggest(qty=1).bin_id, self._suggest(qty=1).bin_id)
