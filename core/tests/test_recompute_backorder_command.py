"""重算命令测试：修正漂移、dry-run 不写库、多商品分别处理。"""

import io

from django.core.management import call_command
from django.test import TestCase

from dn.models import DnDetailModel, DnListModel
from stock.models import StockListModel

TENANT = "tenant-a"


class RecomputeBackorderCommandTest(TestCase):
    def setUp(self):
        self.doc = DnListModel.objects.create(
            dn_code="DN-B", dn_status=2, creater="t", openid=TENANT, customer="C1",
            bar_code="", back_order_label=True,
        )

    def _line(self, code, qty):
        DnDetailModel.objects.create(
            dn_code="DN-B", dn_status=2, goods_code=code, goods_desc=code,
            goods_qty=qty, openid=TENANT, customer="C1", creater="t",
            back_order_label=True,
        )

    def _stock(self, code, value):
        return StockListModel.objects.create(
            goods_code=code, goods_desc=code, openid=TENANT, back_order_stock=value,
        )

    def test_fixes_drifted_counter(self):
        self._line("G1", 5)
        self._line("G1", 3)
        self._stock("G1", 99)             # 明显漂移

        out = io.StringIO()
        call_command("recompute_backorder", "--tenant", TENANT, stdout=out)

        self.assertEqual(StockListModel.objects.get(goods_code="G1").back_order_stock, 8)
        self.assertIn("G1", out.getvalue())

    def test_dry_run_does_not_write(self):
        self._line("G1", 5)
        self._stock("G1", 99)

        out = io.StringIO()
        call_command("recompute_backorder", "--tenant", TENANT, "--dry-run", stdout=out)

        self.assertEqual(StockListModel.objects.get(goods_code="G1").back_order_stock, 99)
        self.assertIn("[dry]", out.getvalue())

    def test_multiple_goods(self):
        self._line("G1", 2)
        self._line("G2", 7)
        self._stock("G1", 0)
        self._stock("G2", 0)

        call_command("recompute_backorder", "--tenant", TENANT, stdout=io.StringIO())
        self.assertEqual(StockListModel.objects.get(goods_code="G1").back_order_stock, 2)
        self.assertEqual(StockListModel.objects.get(goods_code="G2").back_order_stock, 7)

    def test_tenant_filter(self):
        self._line("G1", 4)
        self._stock("G1", 0)
        DnDetailModel.objects.create(
            dn_code="DN-X", dn_status=2, goods_code="G9", goods_desc="G9",
            goods_qty=6, openid="tenant-b", customer="C9", creater="t",
            back_order_label=True,
        )
        StockListModel.objects.create(
            goods_code="G9", goods_desc="G9", openid="tenant-b", back_order_stock=0,
        )

        call_command("recompute_backorder", "--tenant", TENANT, stdout=io.StringIO())
        self.assertEqual(StockListModel.objects.get(goods_code="G1").back_order_stock, 4)
        self.assertEqual(StockListModel.objects.get(goods_code="G9").back_order_stock, 0,
                         "未指定租户的商品不应被处理")

    def test_requires_tenant(self):
        """写命令必须指明租户：不能一次误操作改所有租户的旧计数。"""
        from django.core.management.base import CommandError

        with self.assertRaises(CommandError):
            call_command("recompute_backorder", stdout=io.StringIO())
