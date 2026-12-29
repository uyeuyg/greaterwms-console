"""交叉一致性：同一份真实数据上，六个命令的结论必须互不矛盾。

各自单测都过，不代表合起来不打架。典型的打架方式：
- `risk_signals` 说"继续观察"，`inventory_check` 却报差异；
- `diff_delta` 说"没有新增"，`reconcile_inventory` 却说当下有差异；
- `legacy_write_probe` 说 HIGH，但业务刚跑完（说明探针把正常双写误判了）。

这里用**真实服务**（期初 → 下达 → 拣货 → 发运）造数据，然后把命令都跑一遍：
先验健康状态六方一致，再注入一个漂移，验它们同时转向。
"""

import io
import json

from asn.services.putaway import STAGE_SORTED_BIN
from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.dispatch import dispatch_document
from dn.services.picking import create_picking_tasks
from dn.services.picking_done import PICKED_BIN, confirm_picking
from dn.services.release import build_plans, release_document
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone
from goods.models import ListModel as GoodsModel
from inventory.models import ReconcileRun
from inventory.services.opening import seed_opening_balance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-xcheck"


class CommandConsistencyTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", empty_label=False,
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=20,
            onhand_stock=20, can_order_stock=20,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=20, bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )
        seed_opening_balance(tenant_id=TENANT, warehouse_id=self.wh.id, operator_id="open")

    # ---------- 工具 ----------
    def _call(self, name, *args):
        out = io.StringIO()
        call_command(name, "--tenant", TENANT, *args, stdout=out)
        return out.getvalue()

    def _run_dn(self, code="DN-1", qty=4):
        dn = DnListModel.objects.create(openid=TENANT, dn_code=code, dn_status=1,
                                        customer="c", creater="t")
        detail = DnDetailModel.objects.create(
            openid=TENANT, dn_code=code, dn_status=1, goods_code="G1",
            goods_qty=qty, creater="t",
        )
        StockListModel.objects.filter(openid=TENANT).update(
            dn_stock=int(StockListModel.objects.get(openid=TENANT).dn_stock) + qty)
        release_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                         details=[detail], operator_id="u")
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=2)
        plans = build_plans(tenant_id=TENANT, warehouse_id=self.wh.id, details=[detail])
        create_picking_tasks(tenant_id=TENANT, doc=dn, plans=plans, staff_name="s")
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=3)
        task = PickingListModel.objects.get(openid=TENANT, dn_code=code)
        confirm_picking(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                        lines=[{"goods_code": "G1", "t_code": task.t_code,
                                "bin_name": task.bin_name, "pick_qty": qty}],
                        staff_name="s", operator_id="u")
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=4)
        dispatch_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=dn,
                          operator_id="u")
        DnListModel.objects.filter(pk=dn.pk).update(dn_status=5)

    def _snapshot(self, hours_ago=0):
        run = ReconcileRun.objects.create(
            tenant_id=TENANT, diff_count=0,
            detail={"stocklist": [], "stockbin": [], "allocation": [],
                    "backorder": [], "derived": [], "commitment": []},
        )
        run.ran_at = timezone.now() - timezone.timedelta(hours=hours_ago)
        run.save(update_fields=["ran_at"])

    # ---------- 健康状态：六方一致 ----------
    def test_healthy_state_all_commands_agree(self):
        self._run_dn()
        self._snapshot(hours_ago=2)
        self._snapshot(hours_ago=0)

        check = self._call("inventory_check")
        self.assertIn("可以进入影子期", check, check)
        # 暂存位不计入旧结构健康度：否则每天一条 '无货未标记空 __PICKED__' 的永久提示
        self.assertIn("无货未标记空 0", check, check)
        self.assertNotIn("__PICKED__", check, check)

        reconcile = json.loads(self._call("reconcile_inventory", "--json"))
        self.assertEqual(reconcile["total_diffs"], 0)

        legacy = json.loads(self._call("legacy_write_probe", "--minutes", "60", "--json"))
        self.assertEqual(legacy["confidence"], "CLEAN",
                         f"刚跑完真实业务却被判 {legacy['confidence']}：探针误判了正常双写")

        delta = json.loads(self._call("diff_delta", "--json"))
        self.assertEqual(delta["new_total"], 0)

        risk = json.loads(self._call("risk_signals", "--json"))
        self.assertEqual(risk["overall"], "继续观察", risk)

    # ---------- 注入漂移：它们必须同时转向 ----------
    def test_after_drift_all_commands_turn_red_together(self):
        self._run_dn()
        self._snapshot(hours_ago=2)

        # 旧表被单独改：账本没动、单据没动
        StockListModel.objects.filter(openid=TENANT).update(can_order_stock=99)

        with self.assertRaises(CommandError) as ctx:
            self._call("inventory_check")
        self.assertIn("单头计数层", str(ctx.exception), f"体检未指明差异所在层：{ctx.exception}")

        reconcile = json.loads(self._call("reconcile_inventory", "--json"))
        self.assertGreaterEqual(reconcile["total_diffs"], 1)

        risk = json.loads(self._call("risk_signals", "--json"))
        self.assertNotEqual(risk["overall"], "继续观察", "有漂移时不得给绿灯")

        # 旧表探针在这里**不**作为判据：同一 SKU 刚跑过真实业务（有流水），
        # 之后又被篡改，窗口级归因无法把"这一笔"从正常流水里分出来（已知边界）。
        # 它的 HIGH/LOW 行为由 core.tests.test_legacy_write_probe 在安静期场景下覆盖。
        legacy = json.loads(self._call("legacy_write_probe", "--minutes", "60", "--json"))
        self.assertNotEqual(legacy["confidence"], "HIGH",
                            "有正常业务流水的窗口不应报 HIGH（那是安静期才成立的结论）")

        # 留档一条含差异的快照，diff_delta 必须把它算作"新增"
        self._call("reconcile_inventory", "--record")
        delta = json.loads(self._call("diff_delta", "--json"))
        self.assertGreaterEqual(delta["new_total"], 1, "漂移应被识别为新增差异")

    # ---------- 修复后回到一致 ----------
    def test_after_fix_commands_agree_again(self):
        self._run_dn()
        self._snapshot(hours_ago=2)
        StockListModel.objects.filter(openid=TENANT).update(can_order_stock=99)
        self._call("reconcile_inventory", "--record")

        # 合法修复：以账本为准修旧计数 + 用 ops_log 留痕（C5）。
        # 没有留痕时，探针会把这种修复误判成"还有旧路径在写"——这正是交叉检查抓到的。
        from stock.services.counters import adjust_counters

        current = int(StockListModel.objects.get(openid=TENANT).can_order_stock)
        adjust_counters(tenant_id=TENANT, goods_code="G1",
                        can_order_stock=-(current - 16))
        self._call("ops_log", "--action", "manual_fix", "--operator", "张三",
                   "--note", "层1 计数漂移，以账本为准修回")
        self._snapshot(hours_ago=0)

        check = self._call("inventory_check")
        self.assertIn("可以进入影子期", check, check)
        # 暂存位不计入旧结构健康度：否则每天一条 '无货未标记空 __PICKED__' 的永久提示
        self.assertIn("无货未标记空 0", check, check)
        self.assertNotIn("__PICKED__", check, check)
        risk = json.loads(self._call("risk_signals", "--json"))
        self.assertEqual(risk["overall"], "继续观察", risk)
