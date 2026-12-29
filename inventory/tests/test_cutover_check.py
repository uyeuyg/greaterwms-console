"""切换闸门测试：该拦就拦，该放就放，且误判方向要清楚。

闸门有两个方向的错误，代价完全不同：
- **误放**（条件不足却说可以切换）：把风险带到生产，最严重；
- **误拦**（条件满足却说不行）：人就不用了，转回"我看着差不多"。

所以两类都要测。其中"备份识别"最容易误放——把任意文件当备份，等于没有备份检查。
"""

import io
import os
import tempfile
from datetime import timedelta
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import NO_BATCH, ReconcileRun, StockBalance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

from asn.services.putaway import STAGE_SORTED_BIN
from dn.services.picking_done import PICKED_BIN

TENANT = "tenant-cut"


class CutoverCheckTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        for name in (STAGE_SORTED_BIN, PICKED_BIN):
            BinModel.objects.create(bin_name=name, bin_size="", bin_property="Normal",
                                    creater="t", openid=TENANT, bar_code="", is_staging=True)
        self.goods = GoodsModel.objects.create(
            id=700, goods_code="G1", goods_desc="x", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="x", openid=TENANT,
            goods_qty=10, onhand_stock=10, can_order_stock=10,
        )
        # 库位明细与账本必须同时造，否则"库位明细"层会报差异（测试夹具不完整）
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="x",
            goods_qty=10, pick_qty=0, picked_qty=0, bin_property="Normal",
            t_code="t", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=1, bin_id=self.bin.id, sku_id=700,
            batch_id=NO_BATCH, quality_state="GOOD", business_state="FREE", qty=10,
        )
        self.backup_dir = tempfile.mkdtemp(prefix="cutover-")

    def _run(self, **opts):
        out = io.StringIO()
        call_command("cutover_check", "--tenant", TENANT,
                     "--backup-dir", self.backup_dir, stdout=out, **opts)
        return out.getvalue()

    def _snapshots(self, days=(0, 1, 2), diffs=0):
        for d in days:
            run = ReconcileRun.objects.create(
                tenant_id=TENANT, diff_count=diffs,
                stocklist_diff_count=diffs, stockbin_diff_count=0,
            )
            run.ran_at = timezone.now() - timedelta(days=d)
            run.save(update_fields=["ran_at"])

    def _backup_file(self, name="wms_backup.dump", size=4096):
        p = Path(self.backup_dir) / name
        p.write_bytes(b"x" * size)
        return p

    # ---------- 该放 ----------
    def test_allowed_when_all_conditions_met(self):
        self._snapshots()
        self._backup_file()
        text = self._run()
        self.assertIn("CUTOVER_ALLOWED", text)

    # ---------- 该拦 ----------
    def test_blocked_without_snapshots(self):
        self._backup_file()
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("影子期判据", str(ctx.exception))

    def test_blocked_without_backup(self):
        self._snapshots()
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("备份", str(ctx.exception))

    def test_blocked_when_backup_too_old(self):
        self._snapshots()
        p = self._backup_file()
        old = timezone.now().timestamp() - 48 * 3600
        os.utime(p, (old, old))
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("备份", str(ctx.exception))

    def test_blocked_when_reconcile_dirty(self):
        self._snapshots()
        self._backup_file()
        # 改 can_order_stock：这是"单头计数"层实际比对的字段（goods_qty 不参与该层）
        StockListModel.objects.filter(openid=TENANT).update(can_order_stock=0)
        with self.assertRaises(CommandError) as ctx:
            self._run()
        self.assertIn("对账", str(ctx.exception))

    # ---------- 备份识别的假阳性（最危险的误放） ----------
    def test_source_bak_is_not_counted_as_backup(self):
        """源码快照 `x.py.bak` 绝不能被当成数据库备份。"""
        self._snapshots()
        (Path(self.backup_dir) / "transfers.py.bak").write_bytes(b"x" * 4096)
        with self.assertRaises(CommandError):
            self._run()

    def test_empty_dump_is_not_counted_as_backup(self):
        """中断的 dump 会留下 0 字节文件，不能算可用备份。"""
        self._snapshots()
        self._backup_file(name="wms_backup.dump", size=0)
        with self.assertRaises(CommandError):
            self._run()
