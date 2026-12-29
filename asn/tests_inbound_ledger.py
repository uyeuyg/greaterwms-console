"""入库路径的账本双写：建单→到货→开始分拣→分拣结算→上架。

## 为什么这份测试重要

切换前的入库流程只动旧计数桶（`asn_stock -> pre_load -> pre_sort -> sorted`），
**一行账本都不写**。实测（切换后第一次真实收货）：

```
账本全程为空 -> 层5 报差异（sorted_stock 期望 0 实际 10）
            -> 上架失败：库存不足 __STAGE_SORTED__ 当前 0，需要 10
```

即：影子期第一天就会红，且第一批真实收货没法上架。本文件守住三件事：

1. 每一步账本都跟得上，六层始终为零；
2. 货没上架之前**不能卖**（可用量一直为 0）；
3. 短收/溢余也要记准——那是最容易被漏掉的两个分支。
"""

from django.test import TestCase
from django.utils import timezone

from asn.models import AsnDetailModel, AsnListModel
from asn.services.inbound_ledger import (
    STAGE_ASN,
    STAGE_PRE_LOAD,
    STAGE_PRE_SORT,
    record_arrive,
    record_order,
    record_sort_settle,
    record_sort_start,
)
from asn.services.putaway import STAGE_SORTED_BIN, putaway_lines
from asn.services.sorting import apply_sorting
from binset.models import ListModel as BinModel
from dn.services.backorder import backorder_diffs
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.allocation import available_for
from inventory.services.projection import (
    reconcile,
    reconcile_allocation,
    reconcile_commitments,
    reconcile_derived,
    reconcile_stockbin,
)
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-inbound"


class InboundLedgerTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin_a = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=True,
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            goods_qty=0, onhand_stock=0, can_order_stock=0,
            asn_stock=0, pre_load_stock=0, pre_sort_stock=0, sorted_stock=0,
        )
        self.asn = AsnListModel.objects.create(
            asn_code="ASN-1", asn_status=1, creater="t", openid=TENANT,
            supplier="S", bar_code="",
        )
        self.detail = AsnDetailModel.objects.create(
            asn_code="ASN-1", asn_status=1, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, goods_actual_qty=0, sorted_qty=0, openid=TENANT,
            supplier="S", creater="t",
        )

    # ---------- 工具 ----------
    def _six_zero(self, stage: str):
        self.assertEqual(reconcile(TENANT, StockListModel), [], f"{stage}：层1 单头计数")
        self.assertEqual(reconcile_stockbin(TENANT, StockBinModel), [], f"{stage}：层2 库位明细")
        self.assertEqual(reconcile_allocation(TENANT), [], f"{stage}：层3 预占")
        self.assertEqual(backorder_diffs(TENANT, StockListModel), [], f"{stage}：层4 欠货")
        self.assertEqual(reconcile_derived(TENANT, StockListModel), [], f"{stage}：层5 派生")
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [], f"{stage}：层6 承诺")

    def _ledger(self) -> dict:
        names = dict(BinModel.objects.filter(openid=TENANT).values_list("id", "bin_name"))
        out: dict[str, int] = {}
        for bin_id, qty in StockBalance.objects.filter(tenant_id=TENANT).values_list(
            "bin_id", "qty"
        ):
            out[names.get(bin_id, bin_id)] = out.get(names.get(bin_id, bin_id), 0) + qty
        return {k: v for k, v in out.items() if v}

    def _order(self, qty=10):
        StockListModel.objects.filter(pk=self.stock.pk).update(
            goods_qty=qty, asn_stock=qty,
        )
        record_order(tenant_id=TENANT, goods_code="G1", qty=qty, doc_no="ASN-1",
                     line_no=self.detail.id, operator_id="u-1",
                     warehouse_id=self.wh.id)

    def _arrive(self, qty=10):
        StockListModel.objects.filter(pk=self.stock.pk).update(
            asn_stock=0, pre_load_stock=qty,
        )
        record_arrive(tenant_id=TENANT, goods_code="G1", qty=qty, doc_no="ASN-1",
                      line_no=self.detail.id, operator_id="u-1",
                      warehouse_id=self.wh.id)

    def _sort_start(self, qty=10):
        StockListModel.objects.filter(pk=self.stock.pk).update(
            pre_load_stock=0, pre_sort_stock=qty,
        )
        record_sort_start(tenant_id=TENANT, goods_code="G1", qty=qty, doc_no="ASN-1",
                          line_no=self.detail.id, operator_id="u-1",
                          warehouse_id=self.wh.id)

    def _sort(self, actual=10):
        AsnListModel.objects.filter(pk=self.asn.pk).update(asn_status=3)
        AsnDetailModel.objects.filter(pk=self.detail.pk).update(asn_status=3)
        apply_sorting(tenant_id=TENANT, doc=self.asn,
                      lines=[{"goods_code": "G1", "goods_actual_qty": actual}])

    # ---------- 用例 ----------
    def test_ledger_follows_every_step_and_stays_zero_diff(self):
        self._order()
        self.assertEqual(self._ledger(), {STAGE_ASN: 10})
        self._six_zero("建单后")

        self._arrive()
        self.assertEqual(self._ledger(), {STAGE_PRE_LOAD: 10})
        self._six_zero("到货后")

        self._sort_start()
        self.assertEqual(self._ledger(), {STAGE_PRE_SORT: 10})
        self._six_zero("开始分拣后")

        self._sort(actual=10)
        self.assertEqual(self._ledger(), {STAGE_SORTED_BIN: 10})
        self._six_zero("分拣结算后")

        AsnDetailModel.objects.filter(pk=self.detail.pk).update(asn_status=4)
        putaway_lines(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.asn,
                      lines=[{"goods_code": "G1", "qty": 10}],
                      bin_obj=self.bin_a, operator_id="u-1", staff_name="s")
        self.assertEqual(self._ledger(), {"A-01": 10})
        self._six_zero("上架后")

    def test_not_sellable_before_putaway(self):
        """货在途/待卸/待分拣/已分拣都不能卖——上架才是可用。"""
        for step, act in (
            ("建单", self._order),
            ("到货", self._arrive),
            ("开始分拣", self._sort_start),
            ("分拣结算", lambda: self._sort(actual=10)),
        ):
            act()
            self.assertEqual(available_for(TENANT, self.goods.id), 0,
                             f"{step}后仍然不该可卖")

        AsnDetailModel.objects.filter(pk=self.detail.pk).update(asn_status=4)
        putaway_lines(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.asn,
                      lines=[{"goods_code": "G1", "qty": 10}],
                      bin_obj=self.bin_a, operator_id="u-1", staff_name="s")
        self.assertEqual(available_for(TENANT, self.goods.id), 10, "上架后才可卖")

    def test_short_receipt_returns_shortage_to_outside(self):
        """短收：实收 8 件，差 2 件退回外部；账本只剩 8。"""
        self._order()
        self._arrive()
        self._sort_start()
        self._sort(actual=8)

        self.assertEqual(self._ledger(), {STAGE_SORTED_BIN: 8})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.goods_qty, 8, "总持有量应减到 8（少了 2 件）")
        self._six_zero("短收后")

    def test_over_receipt_books_extra_from_outside(self):
        """溢余：实收 12 件，多出的 2 件从外部入账。"""
        self._order()
        self._arrive()
        self._sort_start()
        self._sort(actual=12)

        self.assertEqual(self._ledger(), {STAGE_SORTED_BIN: 12})
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.goods_qty, 12)
        self._six_zero("溢余后")

    def test_replay_of_each_step_does_not_double_book(self):
        """响应丢失后重放同一动作，账本不得翻倍。"""
        self._order()
        self._order()          # 重放
        self.assertEqual(self._ledger(), {STAGE_ASN: 10}, "建单重放不得翻倍")

        self._arrive()
        record_arrive(tenant_id=TENANT, goods_code="G1", qty=10, doc_no="ASN-1",
                      line_no=self.detail.id, operator_id="u-1",
                      warehouse_id=self.wh.id)
        self.assertEqual(self._ledger(), {STAGE_PRE_LOAD: 10}, "到货重放不得翻倍")

    def test_sort_settle_without_prior_start_is_rejected(self):
        """没有"开始分拣"就结算 -> 从空暂存扣货，必须报错而不是记成负数。"""
        from domain.errors import PreconditionFailed

        with self.assertRaises(PreconditionFailed):
            record_sort_settle(tenant_id=TENANT, goods_code="G1", expected=10,
                               actual=10, doc_no="ASN-1", line_no=self.detail.id,
                               operator_id="u-1", warehouse_id=self.wh.id)
