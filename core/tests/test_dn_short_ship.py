"""短发之后的可见性：缺口 2 件必须能在体检里看到。

按 H2 决定"缺货不建单、只返回数字"，但**发运之后**那个数字就没了：
单据状态变成"已发运"，`back_order_label` 仍是 False，层4 欠货 0 条差异，
缺口只留在 `goods_qty=6 vs picked_qty=4` 这对数字里。

这条用例守住"事后还看得见"，同时确认它只是**提示**——
短发是合法业务，不该让体检退出码失败。
"""

import io

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from dn.services.dispatch import dispatch_document
from dn.services.picking import create_picking_tasks
from dn.services.picking_done import confirm_picking
from dn.services.release import build_plans, release_document
from goods.models import ListModel as GoodsModel
from inventory.services.opening import seed_opening_balance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-short"


class ShortShipVisibilityTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(
            warehouse_name="仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        self.goods = GoodsModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, creater="t", bar_code="",
        )
        BinModel.objects.create(bin_name="A-01", bin_size="M", bin_property="Normal",
                                creater="t", openid=TENANT, bar_code="",
                                empty_label=False)
        StockListModel.objects.create(
            goods_code="G1", goods_desc="螺丝", openid=TENANT, goods_qty=10,
            onhand_stock=10, can_order_stock=10,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="螺丝",
            goods_qty=10, bin_property="Normal", t_code="t",
            create_time=timezone.now(),
        )
        seed_opening_balance(tenant_id=TENANT, warehouse_id=self.wh.id,
                             operator_id="open")

        self.dn = DnListModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, customer="c", creater="t",
        )
        self.detail = DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-1", dn_status=1, goods_code="G1",
            goods_qty=6, creater="t",
        )
        StockListModel.objects.filter(openid=TENANT).update(dn_stock=6)

    def _short_ship(self, pick=4):
        release_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
                         details=[self.detail], operator_id="u-1")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=2)
        plans = build_plans(tenant_id=TENANT, warehouse_id=self.wh.id,
                            details=[self.detail])
        create_picking_tasks(tenant_id=TENANT, doc=self.dn, plans=plans,
                             staff_name="s")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=3)
        task = PickingListModel.objects.get(openid=TENANT, dn_code="DN-1")
        confirm_picking(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
                        lines=[{"goods_code": "G1", "t_code": task.t_code,
                                "bin_name": task.bin_name, "pick_qty": pick}],
                        staff_name="s", operator_id="u-1")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=4)
        dispatch_document(tenant_id=TENANT, warehouse_id=self.wh.id, doc=self.dn,
                          operator_id="u-1")
        DnListModel.objects.filter(pk=self.dn.pk).update(dn_status=5)

    def test_short_ship_is_visible_in_check(self):
        self._short_ship(pick=4)

        out = []
        call_command("inventory_check", "--tenant", TENANT,
                     stdout=type("O", (), {"write": lambda self, m="": out.append(str(m))})())

        text = "".join(out)
        self.assertIn("短发", text, "发运后缺口必须能看到，否则客户两周后来问就查不到")
        self.assertIn("DN-1", text, "提示里要能定位到单号")

    def test_full_ship_produces_no_shortage_hint(self):
        self._short_ship(pick=6)

        out = []
        call_command("inventory_check", "--tenant", TENANT,
                     stdout=type("O", (), {"write": lambda self, m="": out.append(str(m))})())
        self.assertNotIn("短发", "".join(out), "足量发运不该出现短发提示")
