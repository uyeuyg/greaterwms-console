"""库存账本测试：转移、幂等、不变量、以及"扣不动就整笔失败"。

这里不测并发线程（SQLite 下无意义），而是把**可验证的性质**钉死：
- 出=入，总账守恒；
- 结余链自洽（from_balance_after / to_balance_after）；
- 同一幂等键只生效一次；
- 不允许出现负库存，也不允许"数量归零就删行"。
"""

from django.test import TestCase

from domain.errors import PreconditionFailed
from domain.stock import BusinessState, QualityState, StockRef, Transfer
from inventory.models import StockBalance, StockMove
from inventory.services import available_qty, transfer

TENANT = "tenant-a"
WAREHOUSE = 1


def ref(bin_id, quality=QualityState.GOOD, business=BusinessState.FREE, sku=100):
    return StockRef(
        warehouse_id=WAREHOUSE, bin_id=bin_id, sku_id=sku, batch_id=None,
        quality=quality, business=business,
    )


class TransferTest(TestCase):
    def setUp(self):
        self.src = ref(10)
        self.dst = ref(20)
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WAREHOUSE, bin_id=10, sku_id=100, batch_id=None,
            quality_state=QualityState.GOOD.value, business_state=BusinessState.FREE.value,
            qty=50,
        )

    def _transfer(self, qty=10, key="k-1", src=None, dst=None, operator="u-1"):
        return transfer(
            tenant_id=TENANT,
            move=Transfer(src=src or self.src, dst=dst or self.dst, qty=qty),
            ref_type="asn", ref_no="ASN-1", ref_line_no=1,
            operator_id=operator, idempotency_key=key,
        )

    def test_transfer_moves_qty_and_records_balances(self):
        move = self._transfer(qty=10)

        self.assertEqual(available_qty(TENANT, self.src), 40)
        self.assertEqual(available_qty(TENANT, self.dst), 10)
        self.assertEqual(move.qty, 10)
        self.assertEqual(move.from_balance_after, 40)
        self.assertEqual(move.to_balance_after, 10)

    def test_conservation_holds_across_moves(self):
        self._transfer(qty=10, key="k-1")
        self._transfer(qty=5, key="k-2")

        total = sum(
            StockBalance.objects.filter(tenant_id=TENANT).values_list("qty", flat=True)
        )
        self.assertEqual(total, 50, "出与入必须相等，总量守恒")

        second = StockMove.objects.get(idempotency_key="k-2")
        self.assertEqual((second.from_balance_after, second.to_balance_after), (35, 15))

    def test_insufficient_qty_fails_without_side_effects(self):
        with self.assertRaises(PreconditionFailed):
            self._transfer(qty=999)
        self.assertEqual(available_qty(TENANT, self.src), 50)
        self.assertEqual(available_qty(TENANT, self.dst), 0)
        self.assertEqual(StockMove.objects.count(), 0, "失败的转移不能留下流水")

    def test_idempotent_key_applies_once(self):
        first = self._transfer(qty=10, key="same")
        second = self._transfer(qty=10, key="same")

        self.assertEqual(first.pk, second.pk)
        self.assertEqual(StockMove.objects.count(), 1)
        self.assertEqual(available_qty(TENANT, self.src), 40)
        self.assertEqual(available_qty(TENANT, self.dst), 10)

    def test_zero_balance_row_is_kept_not_deleted(self):
        self._transfer(qty=50)
        self.assertEqual(available_qty(TENANT, self.src), 0)
        self.assertTrue(
            StockBalance.objects.filter(
                tenant_id=TENANT, bin_id=10, sku_id=100
            ).exists(),
            "数量归零应保留行（流水不可删原则）",
        )

    def test_change_quality_and_business_state_in_one_move(self):
        dst = ref(20, quality=QualityState.QC, business=BusinessState.HOLD)
        self._transfer(qty=7, dst=dst)
        self.assertEqual(available_qty(TENANT, self.src), 43)
        self.assertEqual(available_qty(TENANT, dst), 7)
        move = StockMove.objects.get()
        self.assertEqual((move.to_quality, move.to_business), ("QC", "HOLD"))

    def test_invalid_transfers_rejected(self):
        with self.assertRaises(ValueError):
            Transfer(src=self.src, dst=self.dst, qty=0)
        with self.assertRaises(ValueError):
            Transfer(src=self.src, dst=self.src, qty=1)
        with self.assertRaises(ValueError):
            Transfer(src=self.src, dst=ref(20, sku=999), qty=1)
        cross = StockRef(
            warehouse_id=2, bin_id=20, sku_id=100, batch_id=None,
            quality=QualityState.GOOD, business=BusinessState.FREE,
        )
        with self.assertRaises(ValueError):
            Transfer(src=self.src, dst=cross, qty=1)

    def test_missing_required_meta_rejected(self):
        with self.assertRaises(ValueError):
            transfer(
                tenant_id=TENANT, move=Transfer(src=self.src, dst=self.dst, qty=1),
                ref_type="asn", ref_no="ASN-1", operator_id="", idempotency_key="k",
            )
        with self.assertRaises(ValueError):
            transfer(
                tenant_id=TENANT, move=Transfer(src=self.src, dst=self.dst, qty=1),
                ref_type="asn", ref_no="ASN-1", operator_id="u", idempotency_key="",
            )

    def test_tenant_isolation(self):
        other = "tenant-b"
        self.assertEqual(available_qty(other, self.src), 0)
        self.assertEqual(available_qty(TENANT, self.src), 50)
