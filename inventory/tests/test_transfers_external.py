"""与外部交换的账本测试：期初/盘盈（只有进）与出库交付/盘亏（只有出）。

这是账本能表达「货从哪来」的前提。没有它，存量库存只能靠直接改余额，
那样一来「为什么多了这批货」就永远没有答案。
"""

from django.test import TestCase

from domain.errors import PreconditionFailed
from domain.stock import BusinessState, QualityState, StockRef, Transfer
from inventory.models import StockMove
from inventory.services import available_qty, transfer

TENANT = "tenant-a"
WH = 1


def ref(bin_id, quality=QualityState.GOOD, business=BusinessState.FREE, sku=100):
    return StockRef(
        warehouse_id=WH, bin_id=bin_id, sku_id=sku, batch_id=None,
        quality=quality, business=business,
    )


class ExternalSidesTest(TestCase):
    def setUp(self):
        self.target = ref(30)

    def _in(self, qty=12, key="open-1"):
        return transfer(
            tenant_id=TENANT,
            move=Transfer(src=None, dst=self.target, qty=qty),
            ref_type="opening", ref_no="OPENING-2026-12-12",
            operator_id="u-1", idempotency_key=key,
        )

    def _out(self, qty=4, key="issue-1"):
        return transfer(
            tenant_id=TENANT,
            move=Transfer(src=self.target, dst=None, qty=qty),
            ref_type="issue", ref_no="DN-1",
            operator_id="u-1", idempotency_key=key,
        )

    def test_inbound_from_external_creates_stock(self):
        move = self._in(qty=12)
        self.assertEqual(available_qty(TENANT, self.target), 12)
        self.assertIsNone(move.from_bin_id)
        self.assertIsNone(move.from_balance_after)
        self.assertEqual(move.to_balance_after, 12)

    def test_outbound_to_external_reduces_stock_and_keeps_row(self):
        self._in(qty=12)
        move = self._out(qty=4)
        self.assertEqual(available_qty(TENANT, self.target), 8)
        self.assertIsNone(move.to_bin_id)
        self.assertIsNone(move.to_balance_after)
        self.assertEqual(move.from_balance_after, 8)

    def test_outbound_beyond_stock_rejected(self):
        self._in(qty=2)
        with self.assertRaises(PreconditionFailed):
            self._out(qty=3)
        self.assertEqual(available_qty(TENANT, self.target), 2)
        self.assertEqual(StockMove.objects.filter(ref_type="issue").count(), 0)

    def test_inbound_idempotent(self):
        first = self._in(qty=5, key="same-open")
        second = self._in(qty=5, key="same-open")
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(available_qty(TENANT, self.target), 5)

    def test_both_sides_none_rejected(self):
        with self.assertRaises(ValueError):
            Transfer(src=None, dst=None, qty=1)

    def test_anchor_uses_dst_for_inbound_and_src_for_outbound(self):
        self.assertEqual(Transfer(src=None, dst=self.target, qty=1).anchor, self.target)
        self.assertEqual(Transfer(src=self.target, dst=None, qty=1).anchor, self.target)
