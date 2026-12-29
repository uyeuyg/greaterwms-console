"""取消出库单 / 新建仓库 / 新建库位 的对话命令测试。"""

import json

from binproperty.models import ListModel as BinPropertyModel
from binset.models import ListModel as BinModel
from binsize.models import ListModel as BinSizeModel
from core.ai.policy import register_agent
from dn.models import DnDetailModel, DnListModel
from django.test import TestCase
from rest_framework.test import APIClient
from staff.models import ListModel as StaffModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-cwb"
AGENT = "rules-v1"
STAFF = 9


class CancelWhBinTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(warehouse_name="仓", warehouse_city="",
                                      warehouse_address="", warehouse_contact="",
                                      warehouse_manager="", creater="t", openid=TENANT)
        UsersModel.objects.create(openid=TENANT, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=STAFF, staff_name="张三", staff_type="普通", openid=TENANT)
        register_agent(tenant_id=TENANT, agent_id=AGENT, full_access=True)
        self.client = APIClient()

    def _chat(self, text):
        r = self.client.post("/ai/api/chat/", data=json.dumps({"text": text}),
                             content_type="application/json",
                             HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        return r.json()

    def test_cancel_dn(self):
        from goods.models import ListModel as GoodsModel
        GoodsModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT,
                                  creater="t", bar_code="", goods_weight=1,
                                  unit_volume=1, goods_price=1, goods_cost=1)
        from stock.models import StockListModel
        StockListModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT,
                                      dn_stock=1, ordered_stock=1)
        doc = DnListModel.objects.create(dn_code="DN-C1", dn_status=1, customer="C1",
                                         creater="t", openid=TENANT, bar_code="")
        DnDetailModel.objects.create(dn_code="DN-C1", dn_status=1, goods_code="G1",
                                     goods_desc="螺丝", goods_qty=1, openid=TENANT,
                                     customer="C1", creater="t")
        body = self._chat("取消出库单 DN-C1 客户改单")
        self.assertIn("已取消出库单", body["reply"], body["reply"])
        doc.refresh_from_db()
        self.assertEqual(int(doc.dn_status), 9)

    def test_create_warehouse(self):
        # 接口约束："You Just Can Add 1 Warehouse" —— 每租户只允许 1 个仓库。
        WarehouseModel.objects.filter(openid=TENANT).delete()
        body = self._chat("建仓库 二号仓")
        self.assertIn("已新建仓库", body["reply"], body["reply"])
        self.assertTrue(WarehouseModel.objects.filter(openid=TENANT,
                                                      warehouse_name="二号仓").exists())

    def test_create_bin_uses_tenant_dictionaries(self):
        BinSizeModel.objects.create(bin_size="M", openid=TENANT, creater="t")
        BinPropertyModel.objects.create(bin_property="Normal", openid=TENANT, creater="t")
        body = self._chat("建库位 C-01")
        self.assertIn("已新建库位", body["reply"], body["reply"])
        row = BinModel.objects.get(openid=TENANT, bin_name="C-01")
        self.assertEqual((row.bin_size, row.bin_property), ("M", "Normal"))

    def test_create_bin_without_dictionaries_is_readable(self):
        body = self._chat("建库位 D-01")
        self.assertIn("缺库位尺寸或属性字典", body["reply"])
        self.assertFalse(body.get("executed"))
