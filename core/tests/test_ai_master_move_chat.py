"""剩余动作的对话命令：客户/供应商、出库建单+明细、移库。

每条都同时断言"接口真的改了库"和"错误路径给出人话"。
移库夹具只需库位、余额与库位明细；若接口有额外前置（如目标库位必须存在），
按实际报错补齐——不猜。
"""

import json

from binset.models import ListModel as BinModel
from customer.models import ListModel as CustomerModel
from stock.models import StockBinModel, StockListModel
from supplier.models import ListModel as SupplierModel
from core.ai.policy import register_agent
from core.models import OpsLog
from django.test import TestCase
from django.utils import timezone
from dn.models import DnDetailModel, DnListModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from rest_framework.test import APIClient
from staff.models import ListModel as StaffModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-mm"
AGENT = "rules-v1"
STAFF = 3


class MasterAndMoveCommandTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT)
        UsersModel.objects.create(openid=TENANT, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=STAFF, staff_name="张三", staff_type="普通", openid=TENANT)
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
            goods_weight=1, unit_volume=1, goods_price=10, goods_cost=8)
        self.bin_a = BinModel.objects.create(bin_name="A-01", bin_size="M",
                                             bin_property="Normal", creater="t",
                                             openid=TENANT, bar_code="", empty_label=True)
        self.bin_b = BinModel.objects.create(bin_name="B-01", bin_size="M",
                                             bin_property="Normal", creater="t",
                                             openid=TENANT, bar_code="", empty_label=True)
        StockListModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT,
                                      goods_qty=5, onhand_stock=5, can_order_stock=5)
        StockBalance.objects.create(tenant_id=TENANT, warehouse_id=self.wh.id,
                                    bin_id=self.bin_a.id, sku_id=self.goods.id,
                                    batch_id=None, quality_state="GOOD",
                                    business_state="FREE", qty=5)
        StockBinModel.objects.create(openid=TENANT, bin_name="A-01", goods_code="G1",
                                     goods_desc="螺丝", goods_qty=5, bin_size="M",
                                     bin_property="Normal", t_code="t",
                                     create_time=timezone.now())
        register_agent(tenant_id=TENANT, agent_id=AGENT, full_access=True)
        self.client = APIClient()

    def _chat(self, text):
        r = self.client.post("/ai/api/chat/", data=json.dumps({"text": text}),
                             content_type="application/json",
                             HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        return r.json()

    def test_create_customer_and_supplier(self):
        body = self._chat("建客户 华东客户")
        self.assertIn("已新建客户", body["reply"])
        self.assertTrue(CustomerModel.objects.filter(openid=TENANT,
                                                     customer_name="华东客户").exists())

        body = self._chat("建供应商 江南供应商")
        self.assertIn("已新建供应商", body["reply"])
        self.assertTrue(SupplierModel.objects.filter(openid=TENANT,
                                                      supplier_name="江南供应商").exists())

    def test_create_dn_and_add_line(self):
        # 客户必须先存在（接口会校验）；先建一个
        self._chat("建客户 C9")
        body = self._chat("建出库单 DN1001 C9")
        self.assertIn("已新建出库单", body["reply"], body["reply"])
        doc = DnListModel.objects.filter(openid=TENANT).exclude(dn_code="").first()
        self.assertIsNotNone(doc, "出库单应已创建")
        real_code = doc.dn_code

        body = self._chat(f"加出库明细 {real_code} G1 3")
        self.assertIn("已为", body["reply"], body["reply"])
        self.assertTrue(DnDetailModel.objects.filter(openid=TENANT, dn_code=real_code,
                                                     goods_code="G1", goods_qty=3).exists())
        self.assertTrue(OpsLog.objects.filter(tenant_id=TENANT, action="ai_action",
                                              operator_id=f"ai:{AGENT}").exists())

    def test_move_bin_command(self):
        body = self._chat("移库 G1 A-01 B-01 2")
        self.assertIn("已移库", body["reply"], body["reply"])
        self.assertEqual(StockBinModel.objects.get(openid=TENANT, bin_name="A-01",
                                                   goods_code="G1").goods_qty, 3)
        self.assertTrue(StockBinModel.objects.filter(openid=TENANT, bin_name="B-01",
                                                     goods_code="G1", goods_qty=2).exists())

    def test_missing_source_bin_is_readable(self):
        body = self._chat("移库 G1 Z-99 B-01 1")
        self.assertIn("没找到库位明细", body["reply"])
        self.assertFalse(body.get("executed"))
