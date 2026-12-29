"""孤儿预占检查：占用可用量却已经没有“等拣货”的单据。

为什么必须有这条检查：
预占占掉可用量，而账本完全正常——六层对账的“预占 <= 可用量”不变量也不会报警。
若单据被绕过流程删掉（ORM 直删、导入脚本、人工 SQL），这部分可用量就永久消失，
现场表现是“明明有货却怎么都下不了单”，且没有任何报错。

两个方向都要测，且**必须断言具体文案**：
只断言“体检失败”是不够的——别的层也会让体检失败，测试会以错误的理由通过。
（第一版就是这样：把孤儿判定摘掉后，三条用例仍然全绿。）
"""

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, DnListModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockAllocation, StockBalance
from stock.models import StockBinModel, StockListModel
from warehouse.models import ListModel as WarehouseModel

from asn.services.putaway import STAGE_SORTED_BIN
from dn.services.picking_done import PICKED_BIN

TENANT = "tenant-orphan"
ORPHAN_PHRASE = "挂在已终结/已删除的单据上"


class OrphanAllocationCheckTest(TestCase):
    def setUp(self):
        self.wh = WarehouseModel.objects.create(
            warehouse_name="主仓", warehouse_city="", warehouse_address="",
            warehouse_contact="", warehouse_manager="", creater="t", openid=TENANT,
        )
        for name in (STAGE_SORTED_BIN, PICKED_BIN):
            BinModel.objects.create(bin_name=name, bin_size="", bin_property="Normal",
                                    creater="t", openid=TENANT, bar_code="", is_staging=True)
        self.goods = GoodsModel.objects.create(
            id=900, goods_code="G1", goods_desc="x", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="",
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="x", openid=TENANT,
            goods_qty=10, onhand_stock=10, can_order_stock=10,
        )
        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="x",
            goods_qty=10, pick_qty=0, picked_qty=0, bin_property="Normal",
            t_code="t", create_time=timezone.now(),
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=self.wh.id, bin_id=self.bin.id, sku_id=900,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=10,
        )

    def _doc(self, code, status, is_delete=False):
        return DnListModel.objects.create(
            openid=TENANT, dn_code=code, dn_status=status, customer="c", creater="t",
            is_delete=is_delete,
        )

    def _alloc(self, doc_no, state="allocated", qty=3, line_no=1):
        return StockAllocation.objects.create(
            tenant_id=TENANT, doc_type="dn", doc_no=doc_no, line_no=line_no,
            sku_id=900, qty=qty, state=state,
        )

    def _align_counter(self, blocking_qty):
        """让旧计数与账本口径一致：可用 = 在库 10 - 阻塞预占。

        必须做：否则“单头计数层”会先报差异，
        孤儿判定到底有没有生效就无从判断（测试会以错误理由通过）。
        """
        StockListModel.objects.filter(openid=TENANT).update(
            can_order_stock=10 - blocking_qty, ordered_stock=0,
        )

    def _run_check(self):
        """跑体检；返回 (是否通过, 完整输出)。"""
        out = []

        class _Out:
            def write(self, msg=""):
                out.append(str(msg))

        try:
            call_command("inventory_check", "--tenant", TENANT, stdout=_Out())
            return True, "\n".join(out)
        except CommandError as exc:
            return False, "\n".join(out) + "\n" + str(exc)

    # ---------- 该报的必须报 ----------
    def test_terminal_doc_with_blocking_alloc_is_reported(self):
        self._doc("DN-CLOSED", 6)          # 已关闭，却仍占着可用量
        self._alloc("DN-CLOSED")
        self._align_counter(3)
        ok, text = self._run_check()
        self.assertFalse(ok, "已终结单据仍占可用量，体检必须报")
        self.assertIn(ORPHAN_PHRASE, text,
                      f"必须是孤儿预占这条在报，而不是别的层；实际：{text[-200:]}")

    def test_missing_doc_is_reported(self):
        self._alloc("DN-GHOST")            # 单据根本不存在
        self._align_counter(3)
        ok, text = self._run_check()
        self.assertFalse(ok, "单据不存在的预占必须报")
        self.assertIn(ORPHAN_PHRASE, text)
        self.assertIn("DN-GHOST", text, "样例里应能看出是哪张单，便于定位")

    def test_soft_deleted_doc_is_reported(self):
        self._doc("DN-DEL", 3, is_delete=True)   # 绕过取消流程直接软删
        self._alloc("DN-DEL")
        self._align_counter(3)
        ok, text = self._run_check()
        self.assertFalse(ok, "单据被软删但预占仍在，必须报")
        self.assertIn(ORPHAN_PHRASE, text)

    # ---------- 不该报的不能报 ----------
    def test_pending_doc_not_reported(self):
        # 用"已下达(2)"这一合法待拣状态，并造出对应明细：
        # 承诺层的 ordered 口径是"明细仍为 2 的预占"，没有明细就会报差异
        self._doc("DN-OK", 2)
        detail = DnDetailModel.objects.create(
            openid=TENANT, dn_code="DN-OK", dn_status=2, goods_code="G1",
            goods_qty=3, creater="t",
        )
        self._alloc("DN-OK", line_no=detail.id)
        # 夹具要与真实一致状态对齐：预占 3 时可用 7、承诺 3，
        # 否则"单头计数层"会因此报差异，测的就不是孤儿预占了
        StockListModel.objects.filter(openid=TENANT).update(
            can_order_stock=7, ordered_stock=3,
        )
        ok, text = self._run_check()
        self.assertTrue(ok, f"正常单据被误报，检查会变成噪音：{text[-200:]}")

    def test_released_alloc_on_closed_doc_not_reported(self):
        self._doc("DN-DONE", 5)            # 已发运
        self._alloc("DN-DONE", state="released")   # 预占已释放，不再占用
        self._alloc("DN-DONE", state="shipped", line_no=2)
        ok, text = self._run_check()
        self.assertTrue(ok, "已释放/已发运的预占不占用可用量，不该报警")
