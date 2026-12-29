"""盘点调账：新受控入口 + 对话命令 + 拒绝路径。

守四件：
1. 对话命令能把账面改成实盘，并写 ai_action 审计（接口返 before/after）；
2. dry-run 只算差额不落库（与 CLI --dry-run 同义）；
3. 缺原因 / 缺操作人 -> 拒绝（服务与入口都卡）；
4. 受限 agent（需审批）不能调账。
"""

import json

from binset.models import ListModel as BinModel
from core.ai.policy import register_agent
from core.models import OpsLog
from django.test import TestCase
from django.utils import timezone
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from rest_framework.test import APIClient
from staff.models import ListModel as StaffModel
from stock.models import StockBinModel, StockListModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-adj"
AGENT = "rules-v1"
STAFF = 5


class AdjustCommandTest(TestCase):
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
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT,
            goods_qty=5, onhand_stock=5, can_order_stock=5)
        self.balance = StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.wh.id, bin_id=self.bin_a.id,
            sku_id=self.goods.id, batch_id=None, quality_state="GOOD",
            business_state="FREE", qty=5)
        StockBinModel.objects.create(openid=TENANT, bin_name="A-01", goods_code="G1",
                                     goods_desc="螺丝", goods_qty=5, bin_size="M",
                                     bin_property="Normal", t_code="t",
                                     create_time=timezone.now())
        register_agent(tenant_id=TENANT, agent_id=AGENT, full_access=True)
        self.client = APIClient()

    def _chat(self, text, agent=None):
        payload = {"text": text}
        if agent:
            payload["agent_id"] = agent
        r = self.client.post("/ai/api/chat/", data=json.dumps(payload),
                             content_type="application/json",
                             HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        return r.json()

    def _balance_qty(self):
        return StockBalance.objects.get(pk=self.balance.pk).qty

    def test_adjust_command_sets_actual_and_audits(self):
        body = self._chat("盘点调整 G1 A-01 8 破损未登记")
        self.assertIn("已调账", body["reply"], body["reply"])
        self.assertEqual(self._balance_qty(), 8)
        self.assertTrue(OpsLog.objects.filter(tenant_id=TENANT, action="ai_action",
                                              operator_id=f"ai:{AGENT}").exists())

    def test_dry_run_does_not_write(self):
        r = self.client.post("/inventory/adjust/", data=json.dumps({
            "bin": "A-01", "goods_code": "G1", "actual_qty": 8,
            "reason": "试算", "dry_run": True}),
            content_type="application/json", HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        body = r.json()
        self.assertTrue(body.get("dry_run"))
        self.assertEqual(body.get("diff"), 3)
        self.assertEqual(self._balance_qty(), 5, "dry-run 不能落库")

    def test_missing_reason_or_operator_refused(self):
        r = self.client.post("/inventory/adjust/", data=json.dumps({
            "bin": "A-01", "goods_code": "G1", "actual_qty": 8}),
            content_type="application/json", HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        self.assertEqual(r.json().get("status_code"), 422)

        r = self.client.post("/inventory/adjust/", data=json.dumps({
            "bin": "A-01", "goods_code": "G1", "actual_qty": 8, "reason": "x"}),
            content_type="application/json", HTTP_TOKEN=TENANT)
        self.assertEqual(r.json().get("status_code"), 403)

    def test_limited_agent_cannot_adjust(self):
        register_agent(tenant_id=TENANT, agent_id="limited",
                       capabilities=["stock.adjust"], approval_mode="required")
        body = self._chat("盘点调整 G1 A-01 8 破损未登记", agent="limited")
        self.assertIn("approval_missing", body["reply"])
        self.assertEqual(self._balance_qty(), 5)
