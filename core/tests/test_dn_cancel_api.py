"""取消接口测试：1/2/3/4 可取消，5 已发运不可取消。"""

from types import SimpleNamespace

from django.test import TestCase
from django.utils import timezone
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from binset.models import ListModel as BinModel
from core.api import DomainAPIException
from core.models import StateTransition
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.picking_done import PICKED_BIN
from dn.views import DnCancelViewSet
from goods.models import ListModel as GoodsModel
from inventory.models import AllocationState, StockAllocation, StockBalance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-a"


class CancelApiTest(TestCase):
    def setUp(self):
        self.warehouse = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        self.picked_bin = BinModel.objects.create(
            bin_name=PICKED_BIN, bin_size="", bin_property="Normal", creater="system",
            openid=TENANT, bar_code="", is_staging=True,
        )

    def _doc(self, status, picked=False):
        doc = DnListModel.objects.create(
            dn_code=f"DN-C{status}", dn_status=status, creater="t", openid=TENANT,
            customer="C1", bar_code="",
        )
        DnDetailModel.objects.create(
            dn_code=doc.dn_code, dn_status=status, goods_code="G1", goods_desc="螺丝",
            goods_qty=5, pick_qty=5, picked_qty=5 if picked else 0, intransit_qty=5 if status == 5 else 0,
            openid=TENANT, customer="C1", creater="t",
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            onhand_stock=0, pick_stock=5, picked_stock=5 if picked else 0, ordered_stock=0,
        )
        if picked:
            PickingListModel.objects.create(
                openid=TENANT, dn_code=doc.dn_code, bin_name="A-01", goods_code="G1",
                pick_qty=5, picked_qty=5, picking_status=1, creater="t", t_code="tc1",
            )
            StockBinModel.objects.create(
                openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
                goods_qty=0, pick_qty=0, picked_qty=5, bin_size="M",
                bin_property="Normal", t_code="tc1", create_time=timezone.now(),
            )
            StockBalance.objects.create(
                tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=self.picked_bin.id,
                sku_id=self.goods.id, batch_id=None,
                quality_state="GOOD", business_state="FREE", qty=5,
            )
            StockBalance.objects.create(
                tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=self.bin.id,
                sku_id=self.goods.id, batch_id=None,
                quality_state="GOOD", business_state="FREE", qty=0,
            )
        else:
            PickingListModel.objects.create(
                openid=TENANT, dn_code=doc.dn_code, bin_name="A-01", goods_code="G1",
                pick_qty=5, picked_qty=0, picking_status=0, creater="t", t_code="tc2",
            )
            StockBinModel.objects.create(
                openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
                goods_qty=5, pick_qty=5, picked_qty=0, bin_size="M",
                bin_property="Normal", t_code="tc2", create_time=timezone.now(),
            )
            StockBalance.objects.create(
                tenant_id=TENANT, warehouse_id=self.warehouse.id, bin_id=self.bin.id,
                sku_id=self.goods.id, batch_id=None,
                quality_state="GOOD", business_state="FREE", qty=5,
            )
        StockAllocation.objects.create(
            tenant_id=TENANT, warehouse_id=self.warehouse.id, doc_type="dn",
            doc_no=doc.dn_code, line_no=1, sku_id=self.goods.id, qty=5,
            state=AllocationState.PICKED.value if picked else AllocationState.ALLOCATED.value,
        )
        return doc

    def _cancel(self, doc):
        factory = APIRequestFactory()
        raw = factory.post(f"/dn/cancel/{doc.pk}/", {"reason": "客户取消"}, format="json",
                           HTTP_OPERATOR="u-1")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=TENANT)
        request.user = SimpleNamespace(is_authenticated=True)

        view = DnCancelViewSet()
        view.request = request
        view.kwargs = {"pk": doc.pk}
        view.action = "create"
        view.format_kwarg = None
        return view.create(request, doc.pk)

    def test_cancel_after_picking_returns_goods(self):
        doc = self._doc(4, picked=True)
        resp = self._cancel(doc)
        self.assertEqual(resp.status_code, 200)

        doc.refresh_from_db()
        self.assertEqual(doc.dn_status, 9)
        self.assertEqual(DnDetailModel.objects.get(dn_code=doc.dn_code).dn_status, 9)
        self.assertEqual(StockAllocation.objects.get(doc_no=doc.dn_code).state,
                         AllocationState.RELEASED.value)

        bin_bal = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.bin.id)
        self.assertEqual(bin_bal.qty, 5, "已拣货物应退回原库位")
        self.assertEqual(StateTransition.objects.filter(event="cancel").count(), 1)

    def test_cancel_before_picking_releases_only(self):
        doc = self._doc(3, picked=False)
        self._cancel(doc)
        bin_bal = StockBalance.objects.get(tenant_id=TENANT, bin_id=self.bin.id)
        self.assertEqual(bin_bal.qty, 5, "未拣的货不动")

    def test_shipped_cannot_be_cancelled(self):
        doc = self._doc(5, picked=True)
        with self.assertRaises(DomainAPIException) as ctx:
            self._cancel(doc)
        self.assertEqual(ctx.exception.status_code, 409)

        doc.refresh_from_db()
        self.assertEqual(doc.dn_status, 5)
        self.assertEqual(StateTransition.objects.count(), 0)
