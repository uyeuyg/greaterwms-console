"""覆盖边界测试：命令必须声明"哪些字段还没被校验"。

零差异被误读成"账全对"是这套机制最现实的风险。
所以这里断言的是**提示存在**，而不是提示写得好不好看。
"""

import io

from django.core.management import call_command
from django.test import TestCase

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance
from stock.models import StockListModel

TENANT = "tenant-a"
WH = 1


class CoverageNoticeTest(TestCase):
    def setUp(self):
        self.goods = GoodsModel.objects.create(
            id=100, goods_code="G1", goods_desc="G1", openid=TENANT, creater="t", bar_code="",
        )
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )
        StockBalance.objects.create(
            tenant_id=TENANT, warehouse_id=WH, bin_id=self.bin.id, sku_id=100,
            batch_id=None, quality_state="GOOD", business_state="FREE", qty=5,
        )
        StockListModel.objects.create(
            goods_code="G1", goods_desc="G1", openid=TENANT,
            can_order_stock=5, onhand_stock=5, sorted_stock=0, picked_stock=0, dn_stock=0,
            goods_qty=5,          # 总持有量＝账本全量（派生层会校验）
        )
        from django.utils import timezone

        from stock.models import StockBinModel

        StockBinModel.objects.create(
            openid=TENANT, bin_name="A-01", goods_code="G1", goods_desc="G1",
            goods_qty=5, bin_property="Normal", t_code="t", create_time=timezone.now(),
        )

    def _run(self, *args):
        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", TENANT, *args, stdout=out)
        return out.getvalue()

    def test_no_notice_when_everything_covered(self):
        """六层齐备后未覆盖字段为空，不再打印提示行。

        这条测试本身是提醒：若日后新增字段却没做不变式，
        应把 UNCOVERED_FIELDS 填回去，让命令如实说明盲区。
        """
        text = self._run()
        self.assertIn("对账一致（已覆盖字段）", text)
        self.assertNotIn("未覆盖字段", text)

    def test_json_mode_exposes_field_list_instead_of_extra_line(self):
        import json

        out = io.StringIO()
        call_command("reconcile_inventory", "--tenant", TENANT, "--json", stdout=out)
        payload = json.loads(out.getvalue())   # 多一行提示就会抛这里
        self.assertEqual(payload["uncovered_fields"], [], "六层齐备后应为空")

    def test_diffs_still_reported(self):
        StockListModel.objects.filter(goods_code="G1").update(can_order_stock=99)
        text = self._run()
        self.assertIn("can_order_stock", text)
