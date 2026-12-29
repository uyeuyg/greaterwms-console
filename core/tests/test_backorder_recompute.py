"""欠货量重算测试：改单、删行、多行合计，以及"计数 == 明细之和"这条不变量。"""

from django.test import TestCase

from dn.models import DnDetailModel, DnListModel
from dn.services.backorder import backorder_total, recompute_backorder
from stock.models import StockListModel

TENANT = "tenant-a"


class BackorderTest(TestCase):
    def setUp(self):
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, back_order_stock=0,
        )
        self.doc = DnListModel.objects.create(
            dn_code="DN-B", dn_status=2, creater="t", openid=TENANT, customer="C1",
            bar_code="", back_order_label=True,
        )

    def _line(self, qty, deleted=False):
        return DnDetailModel.objects.create(
            dn_code="DN-B", dn_status=2, goods_code="G1", goods_desc="螺丝",
            goods_qty=qty, openid=TENANT, customer="C1", creater="t",
            back_order_label=True, is_delete=deleted,
        )

    def test_single_line(self):
        self._line(5)
        self.assertEqual(recompute_backorder(TENANT, "G1"), 5)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.back_order_stock, 5)

    def test_multiple_lines_sum(self):
        self._line(5)
        self._line(3)
        self.assertEqual(recompute_backorder(TENANT, "G1"), 8)

    def test_amend_line_by_rewriting_then_recompute(self):
        line = self._line(5)
        line.goods_qty = 2
        line.save(update_fields=["goods_qty"])

        self.assertEqual(recompute_backorder(TENANT, "G1"), 2,
                         "改单后重算即得事实值，无需判断该加还是该覆盖")

    def test_deleted_line_not_counted(self):
        self._line(5)
        self._line(3, deleted=True)
        self.assertEqual(backorder_total(TENANT, "G1"), 5)

    def test_recompute_is_idempotent(self):
        self._line(4)
        first = recompute_backorder(TENANT, "G1")
        second = recompute_backorder(TENANT, "G1")
        self.assertEqual(first, second)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.back_order_stock, 4)

    def test_no_stock_row_is_not_created(self):
        DnDetailModel.objects.create(
            dn_code="DN-B", dn_status=2, goods_code="NX", goods_desc="不存在",
            goods_qty=3, openid=TENANT, customer="C1", creater="t",
            back_order_label=True,
        )
        self.assertEqual(recompute_backorder(TENANT, "NX"), 0)
        self.assertFalse(StockListModel.objects.filter(goods_code="NX").exists(),
                         "没有欠货事实就不该凭空建库存行")

    def test_counter_equals_detail_sum_invariant(self):
        lines = [self._line(2), self._line(7)]
        recompute_backorder(TENANT, "G1")
        self.stock.refresh_from_db()
        self.assertEqual(
            self.stock.back_order_stock,
            sum(l.goods_qty for l in lines),
            "不变量：计数必须等于未删除欠货明细之和",
        )
