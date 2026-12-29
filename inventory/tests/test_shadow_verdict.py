"""综合判据命令测试：结论必须由判据决定，且每条不达标都能说出原因。

为什么值得测：这是"能不能切换"的唯一机器判据。若它误判成 GO，代价是把影子期跳过；
若它永远 NOT_READY，则没人会用它（人就会转回"我看着差不多"）。
所以既要测"该拒的拒"，也要测"该过的过"。
"""

import io
from datetime import timedelta

from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import NO_BATCH, ReconcileRun, StockBalance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

from asn.services.putaway import STAGE_SORTED_BIN
from dn.services.picking_done import PICKED_BIN

TENANT = "tenant-v"


class ShadowVerdictTest(TestCase):
    def setUp(self):
        self.goods_bins = [
            BinModel.objects.create(
                bin_name=name, bin_size="", bin_property="Normal", creater="t",
                openid=TENANT, bar_code="", is_staging=True,
            )
            for name in (STAGE_SORTED_BIN, PICKED_BIN)
        ]
        # 完整自洽：仓库 + 库位主数据 + 账本 + 旧表 + 库位明细，数量一致（10）
        WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )
        self.goods = GoodsModel.objects.create(
            id=1000, goods_code="G1", goods_desc="x", openid=TENANT,
            creater="t", bar_code="",
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="x", openid=TENANT,
            goods_qty=10, onhand_stock=10, can_order_stock=10,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="x",
            goods_qty=10, pick_qty=0, picked_qty=0, bin_property="Normal",
            t_code="t", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=1, bin_id=self.bin.id, sku_id=self.goods.id,
            batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=10,
        )

    def _snapshot(self, days_ago: int, diffs: int = 0):
        run = ReconcileRun.objects.create(
            tenant_id=TENANT, diff_count=diffs,
            stocklist_diff_count=diffs, stockbin_diff_count=0,
        )
        run.ran_at = timezone.now() - timedelta(days=days_ago)
        run.save(update_fields=["ran_at"])
        return run

    def _run(self, **opts):
        out = io.StringIO()
        from django.core.management import call_command
        call_command("shadow_verdict", "--tenant", TENANT, stdout=out, **opts)
        return out.getvalue()

    def test_not_ready_without_snapshots(self):
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("没有任何对账快照", str(ctx.exception), "原因必须随异常一起给出")

    def test_ready_when_three_clean_days(self):
        for d in (0, 1, 2):
            self._snapshot(d)
        text = self._run()
        self.assertIn("GO_FOR_CUTOVER", text)

    def test_streak_broken_by_dirty_day(self):
        self._snapshot(0)
        self._snapshot(1, diffs=3)      # 昨天有差异
        self._snapshot(2)
        with self.assertRaises(CommandError):
            self._run()

    def test_missing_day_breaks_streak(self):
        self._snapshot(0)
        # 缺 1 天，直接有 2 天前：按判据必须中断（没记录不等于没问题）
        self._snapshot(2)
        with self.assertRaises(CommandError):
            self._run()

    def test_negative_counter_blocks_even_if_clean(self):
        for d in (0, 1, 2):
            self._snapshot(d)
        StockListModel.objects.filter(openid=TENANT).update(can_order_stock=-5)
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("负数", str(ctx.exception))

    def test_missing_staging_bin_blocks(self):
        for d in (0, 1, 2):
            self._snapshot(d)
        BinModel.objects.filter(openid=TENANT, bin_name=PICKED_BIN).delete()
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("暂存库位", str(ctx.exception))

    def test_stale_snapshot_blocks(self):
        for d in (0, 1, 2):
            self._snapshot(d + 2)        # 全部在 2 天前以后，最新也过期
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("小时前", str(ctx.exception))

    def test_reason_listed_for_each_failure(self):
        StockBinModel.objects.create(
            openid=TENANT, bin_name=STAGE_SORTED_BIN, goods_code="G1", goods_desc="x",
            goods_qty=-1, pick_qty=0, picked_qty=0, bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )
        with self.assertRaises(CommandError):
            self._run()
        out = io.StringIO()
        try:
            from django.core.management import call_command
            call_command("shadow_verdict", "--tenant", TENANT, stdout=out)
        except CommandError:
            pass
        text = out.getvalue()
        self.assertIn("库位明细", text, "应指出是库位明细层面的负数")
