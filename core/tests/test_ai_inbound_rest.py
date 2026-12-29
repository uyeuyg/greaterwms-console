"""对话命令补测：分拣结算 / 上架 / 分配自动下达。

这几条是"真实 HTTP 实战"暴露的：预订单(1)必须 neworder 下达(2)才能分配；
入库后两段（分拣结算、上架）原先只有操作员方法，没有命令入口。
"""

import json

from asn.models import AsnListModel
from binproperty.models import ListModel as BinProperty
from binset.models import ListModel as BinModel
from binsize.models import ListModel as BinSize
from core.ai.operator import AiOperator
from core.ai.policy import register_agent
from core.tests.test_ai_operator_inbound import DrfHttpClient
from django.test import TestCase
from django.utils import timezone
from dn.models import DnDetailModel, DnListModel, PickingListModel
from goods.models import ListModel as GoodsModel
from goodsunit.models import ListModel as GoodsUnit
from inventory.models import StockBalance
from rest_framework.test import APIClient
from staff.models import ListModel as StaffModel
from stock.models import StockBinModel, StockListModel
from supplier.models import ListModel as SupplierModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-irs"
AGENT = "rules-v1"
STAFF = 21


class InboundRestAndReleaseTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(warehouse_name="仓", warehouse_city="",
                                      warehouse_address="", warehouse_contact="",
                                      warehouse_manager="", creater="t", openid=TENANT)
        UsersModel.objects.create(openid=TENANT, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=STAFF, staff_name="张三", staff_type="普通", openid=TENANT)
        SupplierModel.objects.create(supplier_name="S1", openid=TENANT, creater="t")
        GoodsUnit.objects.create(goods_unit="件", openid=TENANT, creater="t")
        for app, field, val in (("goodsclass", "goods_class", "五金"),
                                ("goodsbrand", "goods_brand", "通用"),
                                ("goodscolor", "goods_color", "灰"),
                                ("goodsshape", "goods_shape", "圆"),
                                ("goodsspecs", "goods_specs", "M"),
                                ("goodsorigin", "goods_origin", "国产")):
            mod = __import__(f"{app}.models", fromlist=["ListModel"])
            mod.ListModel.objects.create(openid=TENANT, creater="t", **{field: val})
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
            goods_weight=1, unit_volume=1, goods_price=10, goods_cost=8)
        BinSize.objects.create(bin_size="M", openid=TENANT, creater="t")
        BinProperty.objects.create(bin_property="Normal", openid=TENANT, creater="t")
        self.bin = BinModel.objects.create(bin_name="A-01", bin_size="M",
                                           bin_property="Normal", creater="t",
                                           openid=TENANT, bar_code="", empty_label=True)
        StockListModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT,
                                      goods_qty=0, onhand_stock=0, can_order_stock=0)
        register_agent(tenant_id=TENANT, agent_id=AGENT, full_access=True)
        self.client = APIClient()
        self.ai = AiOperator(client=DrfHttpClient(TENANT, str(STAFF)),
                             tenant_id=TENANT, agent_id=AGENT, staff_id=STAFF)

    def _chat(self, text):
        r = self.client.post("/ai/api/chat/", data=json.dumps({"text": text}),
                             content_type="application/json",
                             HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        return r.json()

    def test_inbound_settle_and_putaway_commands(self):
        code = "ASN-IRS-1"
        self.ai.create_asn({"asn_code": code, "supplier": "S1", "asn_status": 1,
                            "bar_code": "x", "creater": "t"}, custom_code=code)
        self.ai.add_lines({"asn_code": code, "supplier": "S1",
                           "goods_code": ["G1"], "goods_qty": [5]})
        self.assertIn("已完成到货确认", self._chat(f"到货 {code}")["reply"])
        self.assertIn("开始分拣", self._chat(f"开始分拣 {code}")["reply"])

        body = self._chat(f"分拣结算 {code}")
        self.assertIn("已分拣结算", body["reply"], body["reply"])
        self.assertEqual(int(AsnListModel.objects.get(openid=TENANT, asn_code=code).asn_status), 4)

        body = self._chat(f"上架 {code} A-01")
        self.assertIn("已上架", body["reply"], body["reply"])
        self.assertEqual(int(AsnListModel.objects.get(openid=TENANT, asn_code=code).asn_status), 5)
        self.assertEqual(int(StockBinModel.objects.get(openid=TENANT, bin_name="A-01",
                                                       goods_code="G1").goods_qty), 5)

    def test_allocate_auto_releases_pre_order(self):
        StockListModel.objects.filter(openid=TENANT, goods_code="G1").update(
            goods_qty=5, onhand_stock=5, can_order_stock=5, dn_stock=5, ordered_stock=5)
        StockBalance.objects.create(tenant_id=TENANT, warehouse_id=self.wh.id, bin_id=self.bin.id,
                                    sku_id=self.goods.id, batch_id=None,
                                    quality_state="GOOD", business_state="FREE", qty=5)
        StockBinModel.objects.create(openid=TENANT, bin_name="A-01", goods_code="G1",
                                     goods_desc="螺丝", goods_qty=5, bin_size="M",
                                     bin_property="Normal", t_code="t", create_time=timezone.now())
        DnListModel.objects.create(dn_code="DN-REL-1", dn_status=1, customer="C1",
                                   creater="t", openid=TENANT, bar_code="")
        DnDetailModel.objects.create(dn_code="DN-REL-1", dn_status=1, goods_code="G1",
                                     goods_desc="螺丝", goods_qty=5, openid=TENANT,
                                     customer="C1", creater="t")
        body = self._chat("分配出库单 DN-REL-1")
        self.assertIn("已下达并分配", body["reply"], body["reply"])
        doc = DnListModel.objects.get(openid=TENANT, dn_code="DN-REL-1")
        self.assertEqual(int(doc.dn_status), 3)
        self.assertTrue(PickingListModel.objects.filter(openid=TENANT, dn_code="DN-REL-1",
                                                        picking_status=0).exists())

    def test_batch_allocate_releases_pre_orders_first(self):
        StockListModel.objects.filter(openid=TENANT, goods_code="G1").update(
            goods_qty=5, onhand_stock=5, can_order_stock=5, dn_stock=5, ordered_stock=5)
        StockBalance.objects.create(tenant_id=TENANT, warehouse_id=self.wh.id, bin_id=self.bin.id,
                                    sku_id=self.goods.id, batch_id=None,
                                    quality_state="GOOD", business_state="FREE", qty=5)
        StockBinModel.objects.create(openid=TENANT, bin_name="A-01", goods_code="G1",
                                     goods_desc="螺丝", goods_qty=5, bin_size="M",
                                     bin_property="Normal", t_code="t", create_time=timezone.now())
        DnListModel.objects.create(dn_code="DN-ALL-1", dn_status=1, customer="C1",
                                   creater="t", openid=TENANT, bar_code="")
        DnDetailModel.objects.create(dn_code="DN-ALL-1", dn_status=1, goods_code="G1",
                                     goods_desc="螺丝", goods_qty=5, openid=TENANT,
                                     customer="C1", creater="t")
        body = self._chat("批量分配出库单")
        self.assertIn("已批量分配", body["reply"], body["reply"])
        self.assertEqual(int(DnListModel.objects.get(openid=TENANT, dn_code="DN-ALL-1").dn_status), 3)
        self.assertTrue(PickingListModel.objects.filter(openid=TENANT, dn_code="DN-ALL-1",
                                                        picking_status=0).exists())
