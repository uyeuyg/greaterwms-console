"""一键体检测试：干净环境给"可以进入影子期"，有漂移给"先修数据"。"""

import io

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-a"
WH = 1


class InventoryCheckTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            id=100, goods_code="G1", goods_desc="G1", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )
        for name in ("__STAGE_SORTED__", "__PICKED__"):
            BinModel.objects.create(
                bin_name=name, bin_size="", bin_property="Normal", creater="system",
                openid=TENANT, bar_code="", is_staging=True,
            )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=100,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=5,
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="G1", openid=TENANT,
            can_order_stock=5, onhand_stock=5, sorted_stock=0, picked_stock=0, dn_stock=0,
            goods_qty=5,          # 总持有量＝在库+已分拣+已拣（派生层会校验）
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="G1",
            goods_qty=5, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )

    def _run(self):
        out = io.StringIO()
        try:
            call_command("inventory_check", "--tenant", TENANT, stdout=out)
        except CommandError:
            pass          # 有问题的场景下命令会以非零退出（新契约），文字仍要检查
        return out.getvalue()

    def _run_expect_failure(self, **kwargs) -> tuple[str, bool]:
        """返回 (输出, 是否以失败退出)。"""
        from django.core.management.base import CommandError as CE

        out = io.StringIO()
        failed = False
        try:
            call_command("inventory_check", stdout=out, **kwargs)
        except CE:
            failed = True

    def _run_expect_failure(self, **kwargs) -> tuple[str, bool]:
        from django.core.management.base import CommandError as CE

        out = io.StringIO()
        failed = False
        try:
            call_command("inventory_check", stdout=out, **kwargs)
        except CE:
            failed = True
        return out.getvalue(), failed

    def test_clean_environment_is_ready(self):
        text = self._run()
        self.assertIn("可以进入影子期", text)
        self.assertIn("六层", text)
        self.assertIn("单头计数=0", text)

    def test_drift_blocks_with_reason(self):
        StockListModel.objects.filter(goods_code="G1").update(onhand_stock=99)
        text = self._run()
        self.assertIn("先修数据", text)
        self.assertIn("派生层", text)

    def test_multi_warehouse_blocks(self):
        WarehouseModel.objects.create(
            warehouse_name="二仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        text = self._run()
        self.assertIn("先修数据", text)
        self.assertIn("2 个仓库", text)

    def test_unknown_tenant_reports_missing_master_data(self):
        text, failed = self._run_expect_failure(tenant="blank")
        self.assertIn("缺仓库主数据", text)
        self.assertIn("先修数据", text)
        self.assertTrue(failed, "有问题时必须以非零退出，否则定时任务永远看到成功")

    def test_empty_database_suggests_opening(self):
        StockBalance.objects.all().delete()
        text, failed = self._run_expect_failure()     # 不指定租户 -> 无账本数据
        self.assertIn("没有账本数据", text)
        self.assertFalse(failed, "没有数据不算问题，不该以失败退出")

    def test_read_only(self):
        before = (
            StockBalance.objects.count(), StockListModel.objects.count(),
            StockBinModel.objects.count(),
        )
        self._run()
        after = (
            StockBalance.objects.count(), StockListModel.objects.count(),
            StockBinModel.objects.count(),
        )
        self.assertEqual(before, after, "体检不得改数据")
