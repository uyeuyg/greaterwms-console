"""旧表写入探针：把"是否还有旧路径在写"变成可执行判据。

要证的四件事：
1. 安静期只改旧表 -> 高置信可疑，并且 `--fail-on-suspect` 会非零退出；
2. 有账本流水 -> 不算可疑（新代码的双写投影是正常的）；
3. 只有单据在改 -> 降级为低置信（单据编辑本来就会动旧计数）；
4. 输出可以被机器读（`--json`）。

这条探针的价值全在"分级"上：一条天天误报的检查最终一定被关掉，
所以只有"账本/预占/单据全都没动、旧表却被改了"才算高置信。
"""

import io
import json

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from dn.models import DnDetailModel, DnListModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockAllocation, StockMove
from stock.models import StockBinModel, StockListModel

TENANT = "tenant-probe"


class LegacyWriteProbeTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.stock = StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=10,
            onhand_stock=10, can_order_stock=10,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )

    def _run(self, *args):
        out = io.StringIO()
        call_command("legacy_write_probe", "--tenant", TENANT, *args, stdout=out)
        return out.getvalue()

    def _move(self):
        StockMove.objects.create(
            tenant_id=TENANT, warehouse_id=1, sku_id=self.goods.id, batch_id=None,
            from_bin_id=None, to_bin_id=1, qty=1, ref_type="adjust",
            ref_no="ADJ", ref_line_no=0, idempotency_key=f"k-{timezone.now().timestamp()}",
            operator_id="t",
        )

    # ---------- 用例 ----------
    def test_quiet_window_with_legacy_change_is_high_confidence(self):
        """账本/预占/单据都没动，只有旧表被改 -> 高置信。"""
        text = self._run("--minutes", "60")
        self.assertIn("LEGACY_WRITE_HIGH", text, text)
        self.assertIn("G1", text)

    def test_fail_on_suspect_exits_nonzero(self):
        with self.assertRaises(SystemExit) as ctx:
            self._run("--minutes", "60", "--fail-on-suspect")
        self.assertEqual(ctx.exception.code, 1)

    def test_ledger_activity_clears_suspicion(self):
        """有新代码的账本流水 -> 旧表变更属于正常双写投影。"""
        self._move()
        text = self._run("--minutes", "60")
        self.assertIn("LEGACY_WRITE_CLEAN", text, text)
        self.assertNotIn("HIGH", text)

    def test_no_ledger_but_docs_changing_is_low_confidence(self):
        """只有单据在改（例如编辑预订单）：降级为低置信，不误报成高危。"""
        DnListModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, customer="c", creater="t",
        )
        DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, goods_code="G1",
            goods_qty=2, creater="t",
        )
        text = self._run("--minutes", "60")
        self.assertIn("LEGACY_WRITE_LOW", text, text)
        self.assertNotIn("HIGH", text)

    def test_allocation_activity_counts_as_legitimate(self):
        """预占变更（例如下达）虽然不写账本，但属于系统内部动作。"""
        StockAllocation.objects.create(
            tenant_id=TENANT, doc_type="dn", doc_no="DN-1", line_no=1,
            sku_id=self.goods.id, qty=1,
        )
        text = self._run("--minutes", "60")
        self.assertIn("LEGACY_WRITE_CLEAN", text, text)

    def test_ops_log_manual_fix_clears_high(self):
        """有"人工修数"留痕时，旧表变更有了归因，不能再判 HIGH。"""
        from core.models import OpsLog

        OpsLog.objects.create(tenant_id=TENANT, action="manual_fix",
                              operator_id="张三", note="以账本为准修旧计数")
        text = self._run("--minutes", "60")
        self.assertIn("LEGACY_WRITE_CLEAN", text, text)
        self.assertNotIn("HIGH", text)

    def test_json_output_is_machine_readable(self):
        payload = json.loads(self._run("--minutes", "60", "--json"))
        self.assertEqual(payload["tenant"], TENANT)
        self.assertIn(payload["confidence"], {"HIGH", "LOW", "CLEAN"})
        self.assertIn("suspect", payload)
