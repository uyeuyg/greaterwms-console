"""POD 签收 / 批量分配 / 建员工 的对话命令测试。"""

import json

from binset.models import ListModel as BinModel
from core.ai.policy import register_agent
from django.test import TestCase
from django.utils import timezone
from dn.models import DnDetailModel, DnListModel, PickingListModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from rest_framework.test import APIClient
from staff.models import ListModel as StaffModel
from stock.models import StockBinModel, StockListModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-pbs"
AGENT = "rules-v1"
STAFF = 11


class PodBatchStaffTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT)
        UsersModel.objects.create(openid=TENANT, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=STAFF, staff_name="张三", staff_type="普通", openid=TENANT)
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
            goods_weight=1, unit_volume=1, goods_price=10, goods_cost=8)
        self.bin = BinModel.objects.create(bin_name="A-01", bin_size="M",
                                           bin_property="Normal", creater="t",
                                           openid=TENANT, bar_code="", empty_label=True)
        register_agent(tenant_id=TENANT, agent_id=AGENT, full_access=True)
        self.client = APIClient()

    def _chat(self, text):
        r = self.client.post("/ai/api/chat/", data=json.dumps({"text": text}),
                             content_type="application/json",
                             HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        return r.json()

    def test_create_staff(self):
        body = self._chat("建员工 李四 拣货员")
        self.assertIn("已新建员工", body["reply"], body["reply"])
        row = StaffModel.objects.get(openid=TENANT, staff_name="李四")
        self.assertEqual(row.staff_type, "拣货员")

    def test_pod_sign_off(self):
        doc = DnListModel.objects.create(dn_code="DN-P1", dn_status=5, customer="C1",
                                         creater="t", openid=TENANT, bar_code="")
        DnDetailModel.objects.create(dn_code="DN-P1", dn_status=5, goods_code="G1",
                                     goods_desc="螺丝", goods_qty=3, openid=TENANT,
                                     customer="C1", creater="t")
        body = self._chat("签收出库单 DN-P1")
        self.assertIn("已签收", body["reply"], body["reply"])
        doc.refresh_from_db()
        self.assertEqual(int(doc.dn_status), 6)

    def test_pod_without_shipped_lines_is_readable(self):
        DnListModel.objects.create(dn_code="DN-P2", dn_status=3, customer="C1",
                                   creater="t", openid=TENANT, bar_code="")
        body = self._chat("签收出库单 DN-P2")
        self.assertIn("没有待签收的明细", body["reply"])

    def test_batch_allocate_pending_docs(self):
        # 一张待分配单 + 库位有货（与出库链夹具同形）
        StockListModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT,
                                      ordered_stock=5, goods_qty=5, onhand_stock=5,
                                      can_order_stock=5, dn_stock=5)
        StockBalance.objects.create(tenant_id=TENANT, warehouse_id=self.wh.id,
                                    bin_id=self.bin.id, sku_id=self.goods.id,
                                    batch_id=None, quality_state="GOOD",
                                    business_state="FREE", qty=5)
        StockBinModel.objects.create(openid=TENANT, bin_name="A-01", goods_code="G1",
                                     goods_desc="螺丝", goods_qty=5, bin_size="M",
                                     bin_property="Normal", t_code="t",
                                     create_time=timezone.now())
        DnListModel.objects.create(dn_code="DN-B1", dn_status=2, customer="C1",
                                   creater="t", openid=TENANT, bar_code="")
        DnDetailModel.objects.create(dn_code="DN-B1", dn_status=2, goods_code="G1",
                                     goods_desc="螺丝", goods_qty=5, openid=TENANT,
                                     customer="C1", creater="t")
        body = self._chat("批量分配出库单")
        self.assertIn("已批量分配", body["reply"], body["reply"])
        self.assertTrue(PickingListModel.objects.filter(openid=TENANT, dn_code="DN-B1",
                                                        picking_status=0).exists())
