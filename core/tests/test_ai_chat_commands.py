"""对话命令执行：到货 / 开始分拣 / 建商品，以及"没权限时不能执行"。

守三件：
1. 命令真的把事做了（状态变了、主数据建出来了），且记成 AI 操作留痕；
2. 没有完全权限（按能力授予、默认需审批）时，命令被拒且库里没动；
3. 演示性 неправильные 输入（查不到的号）给可读原因，不抛异常。
"""

import json

from asn.models import AsnDetailModel, AsnListModel
from core.ai.policy import register_agent
from core.models import OpsLog
from django.test import TestCase
from goods.models import ListModel as GoodsModel
from rest_framework.test import APIClient
from staff.models import ListModel as StaffModel
from stock.models import StockListModel
from supplier.models import ListModel as SupplierModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-chat"
AGENT = "rules-v1"
STAFF = 1


class ChatCommandTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(warehouse_name="仓", warehouse_city="",
                                      warehouse_address="", warehouse_contact="",
                                      warehouse_manager="", creater="t", openid=TENANT)
        UsersModel.objects.create(openid=TENANT, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=STAFF, staff_name="张三", staff_type="普通", openid=TENANT)
        SupplierModel.objects.create(supplier_name="S1", openid=TENANT, creater="t")
        from goodsunit.models import ListModel as GoodsUnit
        GoodsUnit.objects.create(goods_unit="件", openid=TENANT, creater="t")
        for app, field, val in (
            ("goodsclass", "goods_class", "五金"), ("goodsbrand", "goods_brand", "通用"),
            ("goodscolor", "goods_color", "灰"), ("goodsshape", "goods_shape", "圆"),
            ("goodsspecs", "goods_specs", "M"), ("goodsorigin", "goods_origin", "国产"),
        ):
            mod = __import__(f"{app}.models", fromlist=["ListModel"])
            mod.ListModel.objects.create(openid=TENANT, creater="t", **{field: val})
        GoodsModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT,
                                  creater="t", bar_code="", goods_weight=1, unit_volume=1,
                                  goods_price=10, goods_cost=8)
        StockListModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT)
        register_agent(tenant_id=TENANT, agent_id=AGENT, full_access=True)
        self.client = APIClient()
        from core.ai.operator import AiOperator
        from core.tests.test_ai_operator_inbound import DrfHttpClient
        self.ai = AiOperator(client=DrfHttpClient(TENANT, str(STAFF)),
                             tenant_id=TENANT, agent_id=AGENT, staff_id=STAFF)

    def _chat(self, text):
        r = self.client.post("/ai/api/chat/", data=json.dumps({"text": text}),
                             content_type="application/json",
                             HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        return r.json()

    def _mk_asn(self, code="ASN-CHAT-1"):
        """走接口建单+明细：会同步计数与账本（`到货` 依赖账本余额，ORM 直插不行）。"""
        self.ai.create_asn({"asn_code": code, "supplier": "S1", "asn_status": 1,
                            "bar_code": "x", "creater": "t"}, custom_code=code)
        self.ai.add_lines({"asn_code": code, "supplier": "S1",
                           "goods_code": ["G1"], "goods_qty": [5]})
        return code

    def test_receive_command_executes_and_audits(self):
        code = self._mk_asn("ASN-CHAT-1")
        body = self._chat(f"到货 {code}")
        self.assertIn("到货确认", body["reply"])
        self.assertEqual(AsnListModel.objects.get(openid=TENANT, asn_code=code).asn_status, 2)
        self.assertEqual(body.get("executed"), ["asn.receive"])
        self.assertTrue(OpsLog.objects.filter(tenant_id=TENANT, action="ai_action",
                                              operator_id=f"ai:{AGENT}").exists())

    def test_start_sorting_command(self):
        code = self._mk_asn("ASN-CHAT-2")
        self._chat(f"到货 {code}")          # 先到货，状态 2 -> 才能开始分拣
        body = self._chat(f"开始分拣 {code}")
        self.assertIn("开始分拣", body["reply"])
        self.assertEqual(AsnListModel.objects.get(openid=TENANT, asn_code=code).asn_status, 3)

    def test_goods_create_command(self):
        body = self._chat("建商品 G9 垫片 S1")
        self.assertIn("已新建商品", body["reply"])
        self.assertTrue(GoodsModel.objects.filter(openid=TENANT, goods_code="G9").exists())

    def test_unknown_doc_gives_readable_reason(self):
        body = self._chat("到货 ASN-NOPE")
        self.assertIn("没找到入库单", body["reply"])
        self.assertEqual(body.get("executed", []), [])

    def test_agent_without_approval_is_refused(self):
        """按能力授予但没审批：命令不能执行（完全权限才免审批）。"""
        register_agent(tenant_id=TENANT, agent_id="limited", capabilities=["asn.receive"],
                       approval_mode="required")
        code = self._mk_asn("ASN-CHAT-LIMITED")
        r = self.client.post("/ai/api/chat/",
                             data=json.dumps({"text": f"到货 {code}", "agent_id": "limited"}),
                             content_type="application/json",
                             HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        body = r.json()
        self.assertIn("approval_missing", body["reply"])
        self.assertEqual(AsnListModel.objects.get(openid=TENANT, asn_code=code).asn_status, 1)
        self.assertFalse(OpsLog.objects.filter(tenant_id=TENANT, action="ai_action",
                                               operator_id="ai:limited").exists())

    def test_no_agent_means_cannot_execute(self):
        from core.models import AiAgent
        AiAgent.objects.all().delete()
        body = self._chat("到货 ASN-X")
        self.assertIn("还没有登记可用的 AI 操作员", body["reply"])
