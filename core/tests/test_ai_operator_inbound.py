"""AI 操作员第一段真实链路：建单 → 加明细 → 到货确认，全部走**接口**。

这轮要回答的问题不是"代码通不通"，而是：
**给一个 AI 用户权限、但不给它审批时，它能不能把库存改掉？**
答案必须是"不能"。所以这里同时测三件：

1. 有权限 + 有审批 -> 链路能走完，库存与旧计数一致；
2. 有权限、没审批 -> 被拒，且**库里一点没动**；
3. 没有能力 -> 被拒（连审批都不查）。

审计要求：被拒的尝试要能在 OpsLog 里查到原因码（ai_denied），
否则事后只能说"AI 没干"，说不出"它试过什么、被什么挡住"。
"""

from __future__ import annotations

from core.ai.operator import AiOperator
from core.ai.policy import (
    AiDenied,
    approve,
    authorize,
    register_agent,
    request_approval,
)
from core.models import AiApproval, OpsLog
from asn.models import AsnDetailModel, AsnListModel
from django.test import TestCase
from goods.models import ListModel as GoodsModel
from rest_framework.test import APIClient
from staff.models import ListModel as StaffModel
from stock.models import StockListModel
from supplier.models import ListModel as SupplierModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-ai"
AGENT = "rules-v1"
STAFF = 1


class DrfHttpClient:
    """把 DRF 的 APIClient 包成操作员需要的 `request(method, path, payload)`。

    真演练时换成 urllib 指向真实服务，操作员代码不用改。
    """

    def __init__(self, tenant: str, staff: str):
        self.client = APIClient()
        self.tenant = tenant
        self.staff = staff

    def request(self, method: str, path: str, payload: dict | None):
        # 必须显式 format="json"：generic(data=...) 会发成 octet-stream，接口回 415。
        kwargs = {"format": "json", "HTTP_TOKEN": self.tenant,
                  "HTTP_OPERATOR": self.staff}
        if method == "GET":
            resp = self.client.get(path, **kwargs)
        elif method == "POST":
            resp = self.client.post(path, payload or {}, **kwargs)
        elif method == "PUT":
            resp = self.client.put(path, payload or {}, **kwargs)
        else:
            resp = self.client.patch(path, payload or {}, **kwargs)
        try:
            body = resp.json()
        except Exception:                     # noqa: BLE001 - 非 JSON 也要能报错
            body = resp.content[:200]
        return resp.status_code, body


class AiOperatorInboundTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        UsersModel.objects.create(openid=TENANT, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=STAFF, staff_name="张三", staff_type="普通",
                                  openid=TENANT)
        SupplierModel.objects.create(supplier_name="S1", openid=TENANT, creater="t")
        GoodsModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT,
                                  creater="t", bar_code="", goods_weight=1,
                                  unit_volume=1, goods_price=10, goods_cost=8)
        StockListModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT)

        self.client_adapter = DrfHttpClient(TENANT, str(STAFF))
        self.ai = AiOperator(client=self.client_adapter, tenant_id=TENANT,
                             agent_id=AGENT, staff_id=STAFF)

    # ---------- 工具 ----------
    def _asn_payload(self):
        return {"asn_code": "ASN-AI-1", "supplier": "S1", "asn_status": 1,
                "bar_code": "x", "creater": "t"}

    def _detail_payload(self):
        return {"asn_code": "ASN-AI-1", "supplier": "S1",
                "goods_code": ["G1"], "goods_qty": [5]}

    def _approve_all_writes(self, target="ASN-AI-1"):
        for cap in ("asn.create", "asn.receive"):
            row = request_approval(tenant_id=TENANT, agent_id=AGENT,
                                   capability=cap, target=target)
            approve(approval_id=row.pk, approved_by="staff-1")

    def _stock_qty(self):
        row = StockListModel.objects.get(openid=TENANT, goods_code="G1")
        return int(row.asn_stock), int(row.pre_load_stock), int(row.goods_qty)

    # ---------- 用例 ----------
    def test_no_approval_means_no_write(self):
        register_agent(tenant_id=TENANT, agent_id=AGENT, capabilities=["asn.create"])

        with self.assertRaises(AiDenied) as ctx:
            self.ai.create_asn(self._asn_payload())
        self.assertEqual(ctx.exception.code, "approval_missing")

        self.assertEqual(AsnListModel.objects.filter(openid=TENANT).count(), 0,
                         "没有审批却把单据建出来了")
        self.assertTrue(
            OpsLog.objects.filter(tenant_id=TENANT, action="ai_denied").exists(),
            "被拒的尝试要留痕，否则事后查不出它试过什么",
        )

    def test_full_chain_with_approval(self):
        register_agent(tenant_id=TENANT, agent_id=AGENT,
                       capabilities=["asn.create", "asn.receive"])
        self._approve_all_writes()

        created = self.ai.create_asn(self._asn_payload(), custom_code="ASN-AI-1")
        self.ai.add_lines(self._detail_payload())
        # 以接口返回的单号为准（不假设自己传的就是最终号）
        asn = AsnListModel.objects.get(openid=TENANT, asn_code=created["asn_code"])
        self.ai.receive(doc_no="ASN-AI-1", pk=asn.pk)

        asn.refresh_from_db()
        self.assertEqual(int(asn.asn_status), 2, "到货后应进入待卸（状态 2）")
        asn_stock, pre_load, qty = self._stock_qty()
        self.assertEqual((asn_stock, pre_load, qty), (0, 5, 5),
                         "计数应随状态迁移：在途 0 / 待卸 5 / 总量 5")
        self.assertEqual(AsnDetailModel.objects.filter(openid=TENANT).count(), 1)

        acts = list(OpsLog.objects.filter(tenant_id=TENANT, action="ai_action")
                    .values_list("operator_id", flat=True))
        self.assertEqual(set(acts), {f"ai:{AGENT}"}, "审计应记成 AI 身份，而不是员工号")

    def test_capability_not_granted_is_denied(self):
        register_agent(tenant_id=TENANT, agent_id=AGENT, capabilities=[])
        self._approve_all_writes()

        with self.assertRaises(AiDenied) as ctx:
            self.ai.create_asn(self._asn_payload())
        self.assertEqual(ctx.exception.code, "capability_not_granted")

    def test_ai_cannot_self_approve(self):
        register_agent(tenant_id=TENANT, agent_id=AGENT, capabilities=["asn.create"])
        row = request_approval(tenant_id=TENANT, agent_id=AGENT,
                               capability="asn.create", target="ASN-AI-1")
        with self.assertRaises(ValueError):
            approve(approval_id=row.pk, approved_by=f"ai:{AGENT}")
        self.assertEqual(AiApproval.objects.get(pk=row.pk).status, "pending")

    def test_full_access_runs_without_approval_but_is_audited(self):
        """完全权限：免审批直接可执行（用户明确要求），但每一步仍留痕。"""
        register_agent(tenant_id=TENANT, agent_id=AGENT, full_access=True)
        self.ai.create_asn(self._asn_payload())

        self.assertEqual(AsnListModel.objects.filter(openid=TENANT).count(), 1,
                         "完全权限应当能直接建单")
        self.assertTrue(
            OpsLog.objects.filter(tenant_id=TENANT, action="ai_action",
                                  operator_id=f"ai:{AGENT}").exists(),
            "免审批不等于免留痕",
        )

    def test_granted_capability_can_turn_off_approval(self):
        """按能力授予 + 显式关审批：可用（两个选择里的另一个）。"""
        register_agent(tenant_id=TENANT, agent_id=AGENT,
                       capabilities=["asn.create"], approval_mode="none")
        self.ai.create_asn(self._asn_payload())
        self.assertEqual(AsnListModel.objects.filter(openid=TENANT).count(), 1)

    def test_granted_capability_defaults_to_approval_required(self):
        """按能力授予：默认严格（不给 approval_mode 时必须是 required）。"""
        agent = register_agent(tenant_id=TENANT, agent_id=AGENT,
                               capabilities=["asn.create"])
        self.assertEqual(agent.approval_mode, "required")
        with self.assertRaises(AiDenied) as ctx:
            self.ai.create_asn(self._asn_payload())
        self.assertEqual(ctx.exception.code, "approval_missing")

    def test_upstream_error_under_http_200_is_treated_as_failure(self):
        """接口把错误包成 200：AI 必须按 body.status_code 判失败，不能记成成功。"""
        register_agent(tenant_id=TENANT, agent_id=AGENT, capabilities=["asn.create"])
        self._approve_all_writes()

        with self.assertRaises(AiDenied) as ctx:
            # 缺 goods_code/goods_qty：接口会在 body 里回 status_code 4xx
            self.ai.add_lines({"asn_code": "ASN-AI-1", "supplier": "S1"})
        self.assertEqual(ctx.exception.code, "upstream_rejected")
        self.assertFalse(
            OpsLog.objects.filter(tenant_id=TENANT, action="ai_action").exists(),
            "上游失败不能记成 ai_action（那会在审计里造一条假成功）",
        )
        self.assertTrue(
            OpsLog.objects.filter(tenant_id=TENANT, action="ai_denied").exists(),
        )
