"""命令层租户隔离：带 `--tenant A` 跑任何命令，输出里不得出现 B 的任何东西。

为什么补这一层：视图层已有 `test_tenant_isolation.py`（接口不得越权），
但运维命令是另一套代码路径——它们直接查模型，少一个 `filter(tenant_id=...)`
就会把别家的商品编码、差异、留痕打进日志或终端。

测试策略：造两个租户，商品编码与留痕都不同；逐个命令用 `--tenant A` 跑，
断言输出不含 B 的商品编码、不含 B 的租户标识。
"""

import io

from core.models import OpsLog
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone
from goods.models import ListModel as GoodsModel
from inventory.models import ReconcileRun
from inventory.services.opening import seed_opening_balance
from stock.models import StockBinModel, StockListModel
from binset.models import ListModel as BinModel
from warehouse.models import ListModel as WarehouseModel

A = "tenant-iso-a"
B = "tenant-iso-b"
CODE_A = "GA-001"
CODE_B = "GB-002"


class CommandTenantIsolationTest(TestCase):
    def _seed(self, tenant: str, code: str):
        wh = WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=tenant,
        )
        GoodsModel.objects.create(goods_code=code, goods_desc="货", openid=tenant,
                                  creater="t", bar_code="")
        BinModel.objects.create(bin_name="A-01", bin_size="M", bin_property="Normal",
                                creater="t", openid=tenant, bar_code="", empty_label=False)
        StockListModel.objects.create(
            goods_code=code, goods_desc="货", openid=tenant, goods_qty=10,
            onhand_stock=10, can_order_stock=10,
        )
        StockBinModel.objects.create(
            openid=tenant, bin_name="A-01", goods_code=code, goods_desc="货",
            goods_qty=10, bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )
        seed_opening_balance(tenant_id=tenant, warehouse_id=wh.id, operator_id="open")

        # 让 diff_delta / risk_signals 有快照可看（含一条差异，确保输出里会带商品编码）
        for hours_ago, has_diff in ((2, False), (0, True)):
            run = ReconcileRun.objects.create(
                tenant_id=tenant, diff_count=1 if has_diff else 0,
                detail={"stocklist": [{"goods_code": code, "field": "can_order_stock",
                                       "ledger": 10, "legacy": 9, "delta": 1}]
                        if has_diff else [],
                        "stockbin": [], "allocation": [], "backorder": [],
                        "derived": [], "commitment": []},
            )
            run.ran_at = timezone.now() - timezone.timedelta(hours=hours_ago)
            run.save(update_fields=["ran_at"])

        OpsLog.objects.create(tenant_id=tenant, action="cutover", operator_id="op",
                              note=f"切换-{code}")

    def setUp(self):
        self._seed(A, CODE_A)
        self._seed(B, CODE_B)

    def _run(self, name, *args):
        out = io.StringIO()
        try:
            call_command(name, "--tenant", A, *args, stdout=out)
        except (CommandError, SystemExit):
            pass
        return out.getvalue()

    def _commands(self):
        return [
            ("ops_log", ("--list",)),
            ("inventory_check", ()),
            ("reconcile_inventory", ("--json",)),
            ("preflight", ()),
            ("shadow_report", ()),
            ("shadow_verdict", ()),
            ("diff_delta", ("--json",)),
            ("risk_signals", ("--json",)),
            ("legacy_write_probe", ("--json",)),
            ("trace_audit", ()),
        ]

    def test_tenant_scoped_commands_do_not_leak_other_tenant(self):
        leaks = []
        for name, args in self._commands():
            text = self._run(name, *args)
            if CODE_B in text or B in text:
                leaks.append(f"{name} 输出里出现了租户 B 的内容")
        self.assertEqual(leaks, [], "\n".join(leaks))

    def test_commands_do_show_own_tenant(self):
        """反证：输出确实是"有内容的"，不是全都空——否则上面的断言会被空输出骗过。"""
        text = self._run("ops_log", "--list")
        self.assertIn(CODE_A, text, "自身租户的留痕应当出现（说明命令真的查了数据）")

        risk = self._run("risk_signals", "--json")
        self.assertIn(A, risk, "risk_signals 的输出应标明所查租户")

        delta = self._run("diff_delta", "--json")
        self.assertIn(CODE_A, delta, "diff_delta 应当能看到本租户的新增差异商品")
