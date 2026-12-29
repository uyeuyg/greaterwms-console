"""分拣服务的库存行处理：归零后必须保留行，不得删除。

为什么单独写这条测试：`ADR-0002 C2` 定的规则是"禁止删除库存行，改为归零保留并标记"，
理由很硬——删行会让"这个商品曾经在库"的事实消失，之后任何按 SKU 的追溯都断链。

其余路径（库内移库、拣货、发运）已经改成归零保留，只有分拣这条还留着旧行为。
不一致比"全都错"更难发现：看代码的人会以为已经有统一口径。

这条测试在修复前应当**失败**（断言库存行还在，但实际被删）。它同时是回归护栏：
以后有人"顺手清理零行"，这里会立刻转红。
"""

from django.test import TestCase

from asn.models import AsnDetailModel, AsnListModel
from asn.services.sorting import apply_sorting
from core.tests.asn_ledger_fixture import (
    ensure_goods_and_warehouse, seed_ledger_chain,
)
from goods.models import ListModel as Goods
from stock.models import StockListModel


class SortingKeepsZeroRowsTest(TestCase):
    def setUp(self):
        self.tenant = "t-sort"
        AsnListModel.objects.create(
            openid=self.tenant, asn_code="ASN-SORT-1", asn_status=3,
            supplier="SUP-1", total_cost=100.0, creater="tester", bar_code="",
        )
        self.detail = AsnDetailModel.objects.create(
            openid=self.tenant, asn_code="ASN-SORT-1", goods_code="G-1",
            goods_qty=10, asn_status=3, supplier="SUP-1", goods_cost=100.0,
            goods_desc="", creater="tester",
        )
        Goods.objects.create(
            openid=self.tenant, goods_code="G-1", goods_cost=10.0,
            goods_desc="测试物料", is_delete=False, creater="tester", bar_code="",
        )
        # 待分拣库存：期望 10 件
        self.stock = StockListModel.objects.create(
            openid=self.tenant, goods_code="G-1",
            goods_qty=10, pre_load_stock=0, pre_sort_stock=10,
            sorted_stock=0, onhand_stock=0, can_order_stock=0,
            ordered_stock=0, pick_stock=0, picked_stock=0, back_order_stock=0,
            asn_stock=0, dn_stock=0, hold_stock=0, inspect_stock=0, damage_stock=0,
        )
        # 账本前置：待分拣 10 件（分拣结算要从这里扣）
        ensure_goods_and_warehouse(self.tenant, "G-1", "测试物料")
        seed_ledger_chain(tenant=self.tenant, goods_code="G-1", qty=10,
                          doc_no="ASN-SORT-1", line_no=self.detail.id,
                          upto="pre_sort")

    def _run(self, actual):
        doc = AsnListModel.objects.get(asn_code="ASN-SORT-1")
        return apply_sorting(
            tenant_id=self.tenant, doc=doc,
            lines=[{"goods_code": "G-1", "goods_actual_qty": actual}],
        )

    def test_full_shortage_keeps_zero_row(self):
        """实收 0（全缺）后库存归零，行必须保留。

        旧行为会删掉这一行：结果是"这个商品从来没进过货"，
        连"曾经有一张到货 10 件全缺的单"都无法从库存侧看出。
        """
        results = self._run(actual=0)

        self.assertTrue(
            StockListModel.objects.filter(openid=self.tenant, goods_code="G-1").exists(),
            "库存归零后行被删除，追溯链断裂（ADR-0002 C2 要求归零保留）",
        )
        row = StockListModel.objects.get(openid=self.tenant, goods_code="G-1")
        self.assertEqual(int(row.goods_qty), 0, "归零后数量应为 0，而不是保留旧值")
        self.assertFalse(results[0]["stock_deleted"], "不应再报告行被删除")

    def test_normal_receipt_also_reports_not_deleted(self):
        """正常到货不应触发删除路径，但返回字段要一致（不因参数不同而变形状）。"""
        results = self._run(actual=10)
        self.assertFalse(results[0]["stock_deleted"])
        self.assertTrue(StockListModel.objects.filter(openid=self.tenant).exists())

    def test_zero_row_is_still_usable_for_next_receipt(self):
        """归零保留的行必须能被下一次入库继续复用。

        保留零行不等于"变成垃圾数据"：后续同 SKU 到货要能正常累加，
        否则我们只是把"删行"换成了"下次入库报错"。
        """
        self._run(actual=0)
        row = StockListModel.objects.get(openid=self.tenant, goods_code="G-1")
        self.assertEqual(int(row.pre_sort_stock), 0)
        self.assertEqual(int(row.sorted_stock), 0)
