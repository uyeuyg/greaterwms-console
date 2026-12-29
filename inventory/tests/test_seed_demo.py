"""演示数据 + 四层对账的联合测试。

这条测试锁住一个整体性质：**造出来的数据只有一处人为漂移，四层对账就该只报这一条**。

- 报多了：说明造数本身错，或对账误报（会让人不敢信对账）；
- 报少了：说明某层对账漏检（更危险，等于没有防线）。
"""

import io

from django.core.management import call_command
from django.test import TestCase

from dn.services.backorder import backorder_diffs
from inventory.services.projection import (
    reconcile,
    reconcile_allocation,
    reconcile_commitments,
    reconcile_stockbin,
)
from stock.models import StockBinModel, StockListModel

TENANT = "demo-test"


class SeedDemoTest(TestCase):
    def _seed(self):
        out = io.StringIO()
        call_command("seed_demo", "--tenant", TENANT, "--reset", stdout=out)
        return out.getvalue()

    def test_seeded_data_reports_only_known_drift(self):
        self._seed()

        self.assertEqual(reconcile(TENANT, StockListModel), [],
                         "单头计数应全部一致（can_order 已按可用量口径比较）")
        self.assertEqual(reconcile_stockbin(TENANT, StockBinModel), [],
                         "库位明细应与账本一致")
        self.assertEqual(reconcile_allocation(TENANT), [],
                         "预占不应超过可用")
        self.assertEqual(reconcile_commitments(TENANT, StockListModel), [],
                         "承诺类计数（ordered/pick）应与任务一致")

        bo = backorder_diffs(TENANT, StockListModel)
        self.assertEqual(len(bo), 1, f"应只报一处欠货漂移，实际 {bo}")
        self.assertEqual(bo[0].goods_code, "G2")
        self.assertEqual((bo[0].expected, bo[0].actual), (3, 5))

    def test_seed_is_idempotent(self):
        self._seed()
        self._seed()          # 再来一次不应重复造数或报错

        self.assertEqual(reconcile(TENANT, StockListModel), [])
        bo = backorder_diffs(TENANT, StockListModel)
        self.assertEqual(len(bo), 1, "重复执行应仍然只有一处漂移")

    def test_reset_clears_previous_data(self):
        self._seed()
        self._seed()          # 第二次带 --reset，先清空再重建
        self.assertEqual(StockListModel.objects.filter(openid=TENANT).count(), 2,
                         "重置后应只剩演示的 2 个商品")

    def test_command_prints_next_steps(self):
        out = self._seed()
        self.assertIn("reconcile_inventory", out)
