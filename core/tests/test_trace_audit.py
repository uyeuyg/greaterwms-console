"""审计与流水一致性检查的测试。

重点不是"能跑"，而是**该报的要报**：
1. 流水引用了不存在的单据 -> 必须报（否则有孤立库存变动，追不到单据）；
2. "应当动库存"的状态迁移却没有流水 -> 必须报（追责链断在这里）；
3. 审计序号不连续 -> 必须报（漏记或删除）；
4. 单据状态与最后一条审计不一致 / 状态改了却没审计 -> 必须报（状态机被绕过）；
4. 一致场景 -> 必须放行（否则命令永远在报警，没人会用它）；
5. 只读：跑一遍不得改动任何数据。
"""

import io

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from asn.models import AsnListModel
from core.models import StateTransition
from dn.models import DnListModel
from inventory.models import NO_BATCH, StockMove

TENANT = "tenant-trace"


class TraceAuditTest(TestCase):
    def _transition(self, doc_type, doc_no, seq, event, to_state="x"):
        return StateTransition.objects.create(
            tenant_id=TENANT, doc_type=doc_type, doc_no=doc_no, seq=seq,
            from_state="a", to_state=to_state, event=event,
            operator_id="u", payload_hash="0" * 64,
        )

    def _move(self, ref_type, ref_no, qty=1, key=None):
        return StockMove.objects.create(
            tenant_id=TENANT, warehouse_id=1, sku_id=1, batch_id=NO_BATCH,
            # CHECK 约束要求至少有一侧（发货侧或收货侧），这里造入库侧
            to_bin_id=1, to_quality="GOOD", to_business="FREE",
            qty=qty, ref_type=ref_type, ref_no=ref_no, ref_line_no=0,
            idempotency_key=key or f"k-{ref_type}-{ref_no}", operator_id="u",
        )

    def _run(self):
        out = io.StringIO()
        call_command("trace_audit", "--tenant", TENANT, stdout=out)
        return out.getvalue()

    # ---------- 一致 ----------
    def test_consistent_when_everything_lines_up(self):
        AsnListModel.objects.create(asn_code="ASN-1", asn_status=5, creater="t",
                                    openid=TENANT, supplier="S", bar_code="")
        self._transition("asn", "ASN-1", 1, "confirm", to_state="confirmed")
        self._transition("asn", "ASN-1", 2, "putaway", to_state="closed")
        self._move("putaway", "ASN-1")
        self.assertIn("TRACE_CONSISTENT", self._run())

    # ---------- 该报的 ----------
    def test_orphan_move_is_reported(self):
        self._move("putaway", "ASN-NOT-EXIST")
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("不存在的单据", str(ctx.exception))

    def test_putaway_without_move_is_reported(self):
        AsnListModel.objects.create(asn_code="ASN-2", asn_status=5, creater="t",
                                    openid=TENANT, supplier="S", bar_code="")
        self._transition("asn", "ASN-2", 1, "putaway", to_state="closed")
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("没有对应流水", str(ctx.exception))

    def test_ship_without_move_is_reported(self):
        DnListModel.objects.create(dn_code="DN-1", dn_status=5, creater="t",
                                   openid=TENANT, customer="C", bar_code="")
        self._transition("dn", "DN-1", 1, "ship", to_state="shipped")
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("没有对应流水", str(ctx.exception))

    def test_seq_gap_is_reported(self):
        AsnListModel.objects.create(asn_code="ASN-3", asn_status=5, creater="t",
                                    openid=TENANT, supplier="S", bar_code="")
        self._transition("asn", "ASN-3", 1, "confirm", to_state="confirmed")
        self._transition("asn", "ASN-3", 3, "putaway", to_state="closed")   # 缺 seq=2
        self._move("putaway", "ASN-3")
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("序号不连续", str(ctx.exception))

    # ---------- 单据状态与审计对不上 ----------
    def test_status_changed_without_audit_is_reported(self):
        """单据被直接改状态（脚本/人工 SQL/忘了走状态机）——审计里空空如也。"""
        DnListModel.objects.create(dn_code="DN-X", dn_status=3, creater="t",
                                   openid=TENANT, customer="C", bar_code="")
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("没有任何审计记录", str(ctx.exception))

    def test_draft_doc_without_audit_is_not_reported(self):
        """预订单本来就没有迁移，不该被当成"绕过审计"。"""
        DnListModel.objects.create(dn_code="DN-DRAFT", dn_status=1, creater="t",
                                   openid=TENANT, customer="C", bar_code="")
        self.assertIn("TRACE_CONSISTENT", self._run())

    def test_status_drift_from_last_audit_is_reported(self):
        DnListModel.objects.create(dn_code="DN-Y", dn_status=4, creater="t",
                                   openid=TENANT, customer="C", bar_code="")
        self._transition("dn", "DN-Y", 1, "release", to_state="allocated")
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("与最后一条审计不一致", str(ctx.exception))

    def test_unknown_state_key_is_reported(self):
        """状态机改过键却没迁移旧审计数据时，旧审计无法解释当前状态。

        这一条**不能静默跳过**：认不出来就当没问题，等于让检查失效。
        """
        DnListModel.objects.create(dn_code="DN-Z", dn_status=2, creater="t",
                                   openid=TENANT, customer="C", bar_code="")
        self._transition("dn", "DN-Z", 1, "release", to_state="legacy_released")
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("无法识别", str(ctx.exception))

    # ---------- 不误报 ----------
    def test_release_event_does_not_require_move(self):
        """下达（release）只预占、不动物理库存，不该被判成缺口。"""
        DnListModel.objects.create(dn_code="DN-2", dn_status=2, creater="t",
                                   openid=TENANT, customer="C", bar_code="")
        self._transition("dn", "DN-2", 1, "release", to_state="allocated")
        self.assertIn("TRACE_CONSISTENT", self._run())

    # ---------- 只读 ----------
    def test_read_only(self):
        AsnListModel.objects.create(asn_code="ASN-4", asn_status=5, creater="t",
                                    openid=TENANT, supplier="S", bar_code="")
        self._transition("asn", "ASN-4", 1, "putaway", to_state="closed")
        self._move("putaway", "ASN-4")

        before = (StateTransition.objects.count(), StockMove.objects.count())
        self._run()
        after = (StateTransition.objects.count(), StockMove.objects.count())
        self.assertEqual(before, after, "检查命令不得写数据")
