"""迁移日演练：旧格式数据 -> 期初结转 -> 六层对账。

这是上线第一个真实动作：把旧库的 `stocklist` 计数与 `stockbin` 明细搬进账本。
演练要回答一个问题：**结转完成后，六层能不能同时为零？**

不能为零说明期初口径有缺口——那就是上线当天会踩的坑，提前踩掉。
"""

import io

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel
from dn.services.backorder import backorder_diffs
from goods.models import ListModel as GoodsModel
from inventory.services.opening import seed_opening_balance
from inventory.services.projection import (
    reconcile,
    reconcile_allocation,
    reconcile_commitments,
    reconcile_derived,
    reconcile_stockbin,
)
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "migrate-test"
WH = 1


class MigrationDrillTest(TestCase):
    def setUp(self):
        self.warehouse = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            id=100, goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t",
            bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )
        BinModel.objects.create(
            bin_name="H-01", bin_size="M", bin_property="Holding", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )

        # 旧格式数据（账本为空）。
        # 口径：onhand = 物理四桶之和（不含暂存），can_order 只算可用桶。
        #   货架可用 10 + 冻结 2 = 12；另有分拣待上架 5、已拣未发 3（暂存，不计 onhand）。
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            can_order_stock=10, hold_stock=2, onhand_stock=12,
            sorted_stock=5, picked_stock=3, dn_stock=2,
            # 总持有量 = 在库 12 + 已分拣 5 + 已拣 3；发运的前置校验用它
            goods_qty=20,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, bin_property="Normal", t_code="t1", create_time=timezone.now(),
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="H-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=2, bin_property="Holding", t_code="t2", create_time=timezone.now(),
        )

        # 在途预订单：明细 2 件，与 dn_stock 一致
        DnListModel.objects.create(
            dn_code="DN-INFLIGHT", dn_status=1, creater="t", openid=TENANT,
            customer="C1", bar_code="",
        )
        DnDetailModel.objects.create(
            dn_code="DN-INFLIGHT", dn_status=1, goods_code="G1", goods_desc="螺丝",
            goods_qty=2, openid=TENANT, customer="C1", creater="t",
        )

    def _opening(self):
        return seed_opening_balance(
            tenant_id=TENANT, warehouse_id=WH, operator_id="opening",
        )

    def test_opening_clears_all_six_layers(self):
        report = self._opening()
        self.assertGreater(report["staged"] + report["binned"], 0, "期初应当结转了数据")

        self.assertEqual(reconcile(TENANT, StockListModel), [], "第1层 单头计数")
        self.assertEqual(reconcile_stockbin(TENANT, StockBinModel), [], "第2层 库位明细")
        self.assertEqual(reconcile_allocation(TENANT), [], "第3层 预占")
        self.assertEqual(backorder_diffs(TENANT, StockListModel), [], "第4层 欠货")
        self.assertEqual(reconcile_derived(TENANT, StockListModel), [], "第5层 派生计数")
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [], "第6层 承诺计数")

    def test_picked_stock_goes_to_picked_staging(self):
        self._opening()
        from inventory.models import StockBalance
        from inventory.services.projection import STAGE_PICKED_BIN

        picked_bin = BinModel.objects.get(openid=TENANT, bin_name=STAGE_PICKED_BIN)
        row = StockBalance.objects.filter(tenant_id=TENANT, bin_id=picked_bin.id).first()
        self.assertIsNotNone(row, "已拣未发的货必须有账本落点")
        self.assertEqual(row.qty, 3)

    def test_opening_is_idempotent(self):
        self._opening()
        self._opening()          # 再跑一次不应重复入账
        self.assertEqual(reconcile(TENANT, StockListModel), [],
                         "重复结转不得让账本翻倍")

    def test_command_reports_zero_after_opening(self):
        self._opening()
        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", TENANT, "--json", stdout=out)

        import json

        payload = json.loads(out.getvalue())
        self.assertEqual(payload["total_diffs"], 0, f"迁移后应零差异：{payload}")
