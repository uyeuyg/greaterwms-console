"""全链路演练：入库（分拣→上架）→ 出库（下达→分配→拣货→发运→签收）。

这是最接近实战的一条测试：不用 HTTP，直接串服务，逐段断言账本与旧计数，
最后要求**两层对账都为零差异**。任何一段写歪，这里都会红。

覆盖的坑：
- 上架按库位属性映射状态；
- 下达按可拣量承诺（不是需求量）；
- 分配只标预拣、不动在库；
- 拣货把货移到已拣暂存（可用量下降）；
- 发运从已拣暂存对外发出（旧实现这里不记账本，会永久高估）；
- 签收不动库存。
"""

from django.test import TestCase
from django.utils import timezone

from asn.models import AsnDetailModel, AsnListModel
from asn.services.putaway import STAGE_SORTED_BIN, putaway_lines
from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.dispatch import dispatch_document
from dn.services.picking import create_picking_tasks
from dn.services.picking_done import PICKED_BIN, confirm_picking
from dn.services.receipt import confirm_receipt
from dn.services.release import build_plans, release_document
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from inventory.services.projection import reconcile, reconcile_stockbin
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-drill"
WH = 1


class FullFlowDrillTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.stage = BinModel.objects.create(
            bin_name=STAGE_SORTED_BIN, bin_size="", bin_property="Normal",
            creater="system", openid=TENANT, bar_code="", is_staging=True,
        )
        # 期初：10 件已在分拣暂存区等待上架
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.stage.id, sku_id=self.goods.id,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=10,
        )
        # 迁移期数据：旧计数里 goods_qty 是"总在库"，由历史分拣时累加；此处直接给齐
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=10, sorted_stock=10,
        )

    def _qty(self, bin_name):
        bin_obj = BinModel.objects.get(openid=TENANT, bin_name=bin_name)
        row = StockBalance.objects.filter(tenant_id=TENANT, bin_id=bin_obj.id).first()
        return row.qty if row else 0

    def test_end_to_end(self):
        # ---------- 1. 上架：分拣暂存 -> A-01 ----------
        asn_doc = AsnListModel.objects.create(
            asn_code="ASN-DRILL", asn_status=4, creater="t", openid=TENANT,
            supplier="S1", bar_code="",
        )
        asn_detail = AsnDetailModel.objects.create(
            asn_code="ASN-DRILL", asn_status=4, goods_code="G1", goods_desc="螺丝",
            goods_qty=10, goods_actual_qty=10, sorted_qty=0, openid=TENANT,
            supplier="S1", creater="t",
        )
        putaway_lines(
            tenant_id=TENANT, warehouse_id=WH, doc=asn_doc, lines=[{"goods_code": "G1", "qty": 10}],
            bin_obj=self.bin, operator_id="u-1", staff_name="张三",
        )
        self.assertEqual(self._qty(STAGE_SORTED_BIN), 0)
        self.assertEqual(self._qty("A-01"), 10)
        self.stock.refresh_from_db()
        self.assertEqual((self.stock.sorted_stock, self.stock.onhand_stock,
                          self.stock.can_order_stock), (0, 10, 10))

        # ---------- 2. 下达：承诺 6 件 ----------
        dn_doc = DnListModel.objects.create(
            dn_code="DN-DRILL", dn_status=1, creater="t", openid=TENANT,
            customer="C1", bar_code="",
        )
        dn_detail = DnDetailModel.objects.create(
            dn_code="DN-DRILL", dn_status=1, goods_code="G1", goods_desc="螺丝",
            goods_qty=6, openid=TENANT, customer="C1", creater="t",
        )
        StockListModel.objects.filter(pk=self.stock.pk).update(dn_stock=6)

        release_document(
            tenant_id=TENANT, warehouse_id=WH, doc=dn_doc, details=[dn_detail],
        )
        self.stock.refresh_from_db()
        self.assertEqual((self.stock.can_order_stock, self.stock.ordered_stock), (4, 6))
        self.assertEqual(dn_detail.goods_qty, 6, "需求量不得被改写")

        # ---------- 3. 分配：生成拣货任务（不动在库） ----------
        plans = build_plans(tenant_id=TENANT, warehouse_id=WH, details=[dn_detail])
        create_picking_tasks(tenant_id=TENANT, doc=dn_doc, plans=plans, staff_name="张三")

        self.stock.refresh_from_db()
        self.assertEqual((self.stock.ordered_stock, self.stock.pick_stock), (0, 6))
        self.assertEqual(self._qty("A-01"), 10, "分配只标预拣，不动在库")

        # ---------- 4. 拣货：货移入已拣暂存 ----------
        task = PickingListModel.objects.get(openid=TENANT, dn_code=dn_doc.dn_code)
        confirm_picking(
            tenant_id=TENANT, warehouse_id=WH, doc=dn_doc,
            lines=[{"goods_code": "G1", "t_code": task.t_code, "pick_qty": 6}],
            staff_name="张三", operator_id="u-1",
        )
        self.stock.refresh_from_db()
        self.assertEqual(self._qty("A-01"), 4)
        self.assertEqual(self._qty(PICKED_BIN), 6)
        self.assertEqual((self.stock.onhand_stock, self.stock.picked_stock), (4, 6))

        # ---------- 5. 发运：货离开仓库 ----------
        dispatch_document(tenant_id=TENANT, warehouse_id=WH, doc=dn_doc, operator_id="u-1")
        self.assertEqual(self._qty(PICKED_BIN), 0, "发运必须清空已拣暂存（旧实现不记账本）")
        self.stock.refresh_from_db()
        self.assertEqual((self.stock.goods_qty, self.stock.picked_stock), (4, 0))

        # ---------- 6. 签收：不动库存 ----------
        confirm_receipt(
            tenant_id=TENANT, doc=dn_doc,
            lines=[{"goods_code": "G1", "delivery_actual_qty": 6, "delivery_damage_qty": 0}],
        )
        dn_detail.refresh_from_db()
        self.assertEqual(dn_detail.dn_status, 6)
        self.assertEqual(dn_detail.delivery_actual_qty, 6)
        self.assertEqual(self._qty("A-01"), 4, "签收不得再动库存")

        # ---------- 7. 对账：两层都必须零差异 ----------
        self.assertEqual(reconcile(TENANT, StockListModel), [], "单头计数与账本必须一致")
        self.assertEqual(reconcile_stockbin(TENANT, StockBinModel), [], "库位明细与账本必须一致")

        # 账本守恒：初始 10 = 库内 4 + 出库 6
        self.assertEqual(self._qty("A-01") + 6, 10)
