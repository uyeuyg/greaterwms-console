"""旧结构健康度统计的测试：只统计、不改数据、能把问题分类数出来。"""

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


class LegacyHealthTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            id=100, goods_code="G1", goods_desc="螺丝", openid=TENANT,
            creater="t", bar_code="",
        )
        self.bin_a = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=False,
        )
        self.bin_b = BinModel.objects.create(
            bin_name="B-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=True,   # 错标：实际有货
        )
        self.bin_c = BinModel.objects.create(
            bin_name="C-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=False,  # 错标：实际无货
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            can_order_stock=13, onhand_stock=13,
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin_a.id, sku_id=100,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=13,
        )
        # A-01 多行（旧结构）
        for qty in (5, 8):
            StockBinModel.objects.create(
                openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
                goods_qty=qty, bin_property="Normal", t_code="t", create_time=timezone.now(),
            )
        # B-01 有货但被标记为空
        StockBinModel.objects.create(
            openid=TENANT, bin_name="B-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=1, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )
        # 一行三项归零
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=0, pick_qty=0, picked_qty=0, bin_property="Normal",
            t_code="t", create_time=timezone.now(),
        )

    def _run_capturing(self, **kwargs) -> tuple[str, bool]:
        """运行体检并返回 (输出, 是否以失败退出)。"""
        from django.core.management.base import CommandError as _CE

        out = io.StringIO()
        failed = False
        try:
            call_command("inventory_check", stdout=out, **kwargs)
        except _CE:
            failed = True
        return out.getvalue(), failed

    def _run(self):
        text, _failed = self._run_capturing(tenant=TENANT)
        return text


    def test_counts_multi_row_groups(self):
        text = self._run()
        self.assertIn("多行库位 1 组", text)

    def test_counts_zero_rows(self):
        self.assertIn("零行 1 行", self._run())

    def test_detects_empty_label_mismatch(self):
        text = self._run()
        self.assertIn("标记空但有货 1", text, "B-01 有货却被标记为空")
        self.assertIn("无货未标记空 1", text, "C-01 没货却没标记为空")

    def test_negative_rows_are_problems(self):
        # C-01 原本没有行，必须先建一行再给负数（update 匹配不到会静默无效）
        row = StockBinModel.objects.create(
            openid=TENANT, bin_name="C-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=0, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )
        StockBinModel.objects.filter(pk=row.pk).update(goods_qty=-3)
        text = self._run()
        self.assertIn("负数量 1 行", text)
        self.assertIn("需处理", text)

    def test_read_only(self):
        before = (
            StockBinModel.objects.count(),
            BinModel.objects.filter(empty_label=True).count(),
        )
        self._run()
        after = (
            StockBinModel.objects.count(),
            BinModel.objects.filter(empty_label=True).count(),
        )
        self.assertEqual(before, after, "体检不得改动行数或标记")
