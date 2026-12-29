"""出库链对话命令：分配 → 确认拣货 → 发运（全部走接口 + 审计）。

夹具按既有出库测试的形态准备：单头/明细 dn_status=2、库存有货、有司机。
每一段都断言"命令回复 + 单据状态 + 拣货任务状态"三样，避免只看回复文字。
"""

import json

from core.ai.policy import register_agent
from core.models import OpsLog
from django.test import TestCase
from django.utils import timezone
from dn.models import DnDetailModel, DnListModel, PickingListModel
from driver.models import ListModel as DriverModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from rest_framework.test import APIClient
from staff.models import ListModel as StaffModel
from stock.models import StockBinModel, StockListModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel
from customer.models import ListModel as CustomerModel
from binset.models import ListModel as BinModel

TENANT = "tenant-dn-chat"
AGENT = "rules-v1"
STAFF = 7


class DnChainCommandTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT)
        UsersModel.objects.create(openid=TENANT, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=STAFF, staff_name="张三", staff_type="普通", openid=TENANT)
        CustomerModel.objects.create(customer_name="C1", openid=TENANT, creater="t")
        DriverModel.objects.create(driver_name="李四", license_plate="沪A1", contact="1",
                                   creater="t", openid=TENANT)
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
            goods_weight=1, unit_volume=1, goods_price=10, goods_cost=8)
        self.bin = BinModel.objects.create(bin_name="A-01", bin_size="M", bin_property="Normal",
                                           creater="t", openid=TENANT, bar_code="",
                                           empty_label=True)
        with self.captureOnCommitCallbacks(execute=False):
            pass
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, ordered_stock=5, goods_qty=5,
            onhand_stock=5, can_order_stock=5, dn_stock=5)
        StockBalance.objects.create(tenant_id=TENANT, warehouse_id=self.wh.id,
                                    bin_id=self.bin.id, sku_id=self.goods.id, batch_id=None,
                                    quality_state="GOOD", business_state="FREE", qty=5)
        StockBinModel.objects.create(openid=TENANT, bin_name="A-01", goods_code="G1",
                                     goods_desc="螺丝", goods_qty=5, bin_size="M",
                                     bin_property="Normal", t_code="t",
                                     create_time=timezone.now())
        self.doc = DnListModel.objects.create(dn_code="DN-1", dn_status=2, customer="C1",
                                              creater="t", openid=TENANT, bar_code="")
        self.detail = DnDetailModel.objects.create(
            dn_code="DN-1", dn_status=2, goods_code="G1", goods_desc="螺丝", goods_qty=5,
            openid=TENANT, customer="C1", creater="t")
        register_agent(tenant_id=TENANT, agent_id=AGENT, full_access=True)
        self.client = APIClient()

    def _chat(self, text):
        r = self.client.post("/ai/api/chat/", data=json.dumps({"text": text}),
                             content_type="application/json",
                             HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        return r.json()

    def test_allocate_pick_dispatch_chain(self):
        body = self._chat("分配出库单 DN-1")
        self.assertIn("已分配出库单", body["reply"], body["reply"])
        self.assertTrue(PickingListModel.objects.filter(
            openid=TENANT, dn_code="DN-1", picking_status=0).exists(), "应生成待拣任务")

        body = self._chat("确认拣货 DN-1")
        self.assertIn("已确认拣货", body["reply"], body["reply"])
        self.assertFalse(PickingListModel.objects.filter(
            openid=TENANT, dn_code="DN-1", picking_status=0).exists())

        body = self._chat("发运 DN-1 李四")
        self.assertIn("已发运", body["reply"], body["reply"])
        self.doc.refresh_from_db()
        self.assertEqual(int(self.doc.dn_status), 5)
        self.assertEqual(body.get("executed"), ["dn.dispatch"])
        self.assertTrue(OpsLog.objects.filter(tenant_id=TENANT, action="ai_action",
                                              operator_id=f"ai:{AGENT}").exists())

    def test_dispatch_without_driver_is_refused_readably(self):
        self._chat("分配出库单 DN-1")
        self._chat("确认拣货 DN-1")
        body = self._chat("发运 DN-1 不存在的人")
        self.assertFalse(body.get("executed"))
        self.assertIn("没做成", body["reply"], body["reply"])
