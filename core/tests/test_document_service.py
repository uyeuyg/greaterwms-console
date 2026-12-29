"""服务层测试：证明"状态与审计要么同时生效，要么同时不生效"。

重点不是覆盖率，而是三条硬性质：
1. 合法迁移 -> 状态更新且恰一条审计；
2. 非法迁移 -> 状态不变且无审计；
3. 审计写入失败 -> 状态回滚（事务原子性，不靠口头保证）。
"""

from django.test import TestCase

from asn.models import AsnListModel
from core.models import StateTransition
from core.services import apply_transition
from domain.errors import IllegalTransition, PreconditionFailed


class ApplyTransitionTest(TestCase):
    def setUp(self):
        self.doc = AsnListModel.objects.create(
            asn_code="ASN-0001",
            asn_status=1,
            creater="tester",
            openid="tenant-a",
            supplier="",
            bar_code="",
        )

    def _apply(self, event="confirm", operator="u-1", payload=None, doc_type="asn", **kwargs):
        return apply_transition(
            doc_model=AsnListModel,
            pk=self.doc.pk,
            doc_no=self.doc.asn_code,
            event=event,
            operator_id=operator,
            state_field="asn_status",
            payload=payload,
            doc_type=doc_type,
            **kwargs,
        )

    def test_legal_transition_updates_state_and_writes_one_audit(self):
        doc, fact = self._apply(payload={"asn_code": "ASN-0001"})
        doc.refresh_from_db()
        self.assertEqual(doc.asn_status, 2)
        self.assertEqual(StateTransition.objects.count(), 1)
        row = StateTransition.objects.get()
        self.assertEqual((row.from_state, row.to_state, row.event), ("draft", "confirmed", "confirm"))
        self.assertEqual(row.tenant_id, "tenant-a")
        self.assertEqual(len(row.payload_hash), 64)
        self.assertEqual(fact.seq, 1)

    def test_seq_increases_monotonically_per_document(self):
        self._apply("confirm")
        self._apply("arrive")
        self._apply("sort")
        seqs = list(StateTransition.objects.order_by("seq").values_list("seq", flat=True))
        self.assertEqual(seqs, [1, 2, 3])

    def test_illegal_transition_leaves_state_and_audit_untouched(self):
        self._apply("confirm")
        before = StateTransition.objects.count()
        with self.assertRaises(IllegalTransition):
            self._apply("confirm")
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 2)
        self.assertEqual(StateTransition.objects.count(), before)

    def test_audit_failure_rolls_back_state_change(self):
        # operator 为空会触发 TransitionFact 校验失败，此时 doc.save() 已执行
        with self.assertRaises(ValueError):
            self._apply(operator="")
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.asn_status, 1, "审计写入失败时状态必须回滚")
        self.assertEqual(StateTransition.objects.count(), 0)

    def test_unknown_state_code_rejected(self):
        AsnListModel.objects.filter(pk=self.doc.pk).update(asn_status=77)
        with self.assertRaises(ValueError):
            self._apply("confirm")

    def test_doc_type_defaults_to_asn_machine(self):
        doc, fact = self._apply(doc_type="asn")
        self.assertEqual(doc.asn_status, 2)
        self.assertEqual(fact.doc_type, "asn")

    def test_missing_machine_and_type_rejected(self):
        with self.assertRaises(ValueError):
            self._apply(machine=None, doc_type=None)

    def test_state_check_precedes_precondition(self):
        """非法状态必须先报 409，不能让前置条件把冲突掩盖成 422。"""
        self._apply("confirm")
        invoked = []

        def precondition():
            invoked.append(True)
            raise PreconditionFailed("不该被执行")

        with self.assertRaises(IllegalTransition):
            self._apply("confirm", precondition=precondition)
        self.assertEqual(invoked, [], "状态已非法时不应再执行前置校验")

    def test_payload_hash_is_stable_for_same_payload(self):
        self._apply("confirm", payload={"a": 1, "b": 2})
        first = StateTransition.objects.get(seq=1).payload_hash
        AsnListModel.objects.filter(pk=self.doc.pk).update(asn_status=1)
        StateTransition.objects.all().delete()
        self._apply("confirm", payload={"b": 2, "a": 1})
        self.assertEqual(StateTransition.objects.get(seq=1).payload_hash, first)
