"""单号分配器：不重号、不撞历史号、跨天归零、不回收。

这些用例守的是"同号即串单"的前置条件——分配器只要退化成"读末号"，
两单同号就会再次发生。并发安全性由 PG 上的并发演练另外覆盖
（sqlite 的 select_for_update 是空实现，测不出并发）。
"""

from asn.models import AsnListModel
from core.models import DocNumberSeq
from core.services.doc_number import next_doc_code
from django.test import TestCase
from django.utils import timezone

A = "tenant-seq-a"
B = "tenant-seq-b"


def today() -> str:
    return timezone.now().strftime("%Y%m%d")


class NextDocCodeTest(TestCase):
    def test_sequential_for_same_tenant(self):
        first = next_doc_code(A, "ASN")
        second = next_doc_code(A, "ASN")
        self.assertEqual(first, f"ASN{today()}1")
        self.assertEqual(second, f"ASN{today()}2")
        self.assertNotEqual(first, second)

    def test_tenant_isolated(self):
        a1 = next_doc_code(A, "ASN")
        b1 = next_doc_code(B, "ASN")
        self.assertEqual(a1, f"ASN{today()}1")
        self.assertEqual(b1, f"ASN{today()}1", "不同租户各自从 1 开始")

    def test_doc_types_isolated(self):
        next_doc_code(A, "ASN")
        dn1 = next_doc_code(A, "DN")
        self.assertEqual(dn1, f"DN{today()}1")

    def test_seeds_from_existing_max(self):
        """首次使用时从存量最大号往后接，不能与历史单撞号。"""
        AsnListModel.objects.create(openid=A, asn_code=f"ASN{today()}3", asn_status=1,
                                    supplier="S1", creater="t", bar_code="")
        AsnListModel.objects.create(openid=A, asn_code=f"ASN{today()}7", asn_status=1,
                                    supplier="S1", creater="t", bar_code="")
        self.assertEqual(next_doc_code(A, "ASN"), f"ASN{today()}8")

    def test_day_rollover_resets_and_reseeds(self):
        row = DocNumberSeq.objects.create(
            tenant_id=A, doc_type="ASN", day="20000101", last_no=99,
        )
        self.assertEqual(next_doc_code(A, "ASN"), f"ASN{today()}1")
        row.refresh_from_db()
        self.assertEqual(row.day, today())
        self.assertEqual(row.last_no, 1)

    def test_deleted_doc_number_is_not_reused(self):
        first = next_doc_code(A, "ASN")
        AsnListModel.objects.create(openid=A, asn_code=first, asn_status=1,
                                    supplier="S1", creater="t", bar_code="")
        AsnListModel.objects.filter(openid=A, asn_code=first).update(is_delete=True)
        second = next_doc_code(A, "ASN")
        self.assertNotEqual(first, second, "删单不回收号：回收会让追溯更乱")

    def test_unknown_doc_type_rejected(self):
        with self.assertRaises(ValueError):
            next_doc_code(A, "XX")
