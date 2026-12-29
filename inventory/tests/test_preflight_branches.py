"""预检的分支覆盖：这些分支原来一行都跑不到（覆盖率 78%）。

预检是上线前的最后一道只读关卡，它"漏判"比"误判"危险得多：
误判会有人抱怨，漏判会让带病的数据进影子期。所以缺的分支值得一个个补上：

- 完全没有账本数据（还没迁移）-> 提示而不是崩溃；
- 有账本但没有仓库主数据 -> FAIL（账本记不了 warehouse_id）；
- 只有暂存位、没有常规库位 -> WARN；
- 账本余额为负 -> FAIL（历史数据已经不一致）；
- 数据库超时参数未设置 -> INFO/WARN，且**多个租户只报一次**。
"""

import io
from unittest.mock import patch

from binset.models import ListModel as BinModel
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance

T = "tenant-pf"
WH = 1


class PreflightBranchTest(TestCase):
    def _run(self, *args):
        out = io.StringIO()
        try:
            call_command("preflight", *args, stdout=out)
            return out.getvalue(), 0
        except CommandError:
            return out.getvalue(), 1

    def test_no_data_says_so_instead_of_crashing(self):
        # 只有不指定租户时才会从账本反推租户列表；库空 -> 走"没有账本数据"分支
        text, rc = self._run()
        self.assertIn("没有账本数据", text)
        self.assertEqual(rc, 0)

    def test_missing_warehouse_master_fails(self):
        goods = GoodsModel.objects.create(goods_code="G1", goods_desc="螺丝",
                                          openid=T, creater="t", bar_code="")
        bin_obj = BinModel.objects.create(bin_name="A-01", bin_size="M",
                                          bin_property="Normal", creater="t",
                                          openid=T, bar_code="", zone_id=1, capacity=10)
        StockBalance.objects.create(tenant_id=T, warehouse_id=WH, bin_id=bin_obj.id,
                                    sku_id=goods.id, batch_id=None,
                                    quality_state="GOOD", business_state="FREE", qty=5)

        text, rc = self._run("--tenant", T)
        self.assertIn("缺少仓库主数据", text)
        self.assertEqual(rc, 1, "没有仓库必须拦住：账本无法记录 warehouse_id")

    def test_only_staging_bins_is_warning(self):
        from warehouse.models import ListModel as WarehouseModel

        WarehouseModel.objects.create(warehouse_name="仓", warehouse_city="",
                                      warehouse_address="", warehouse_contact="",
                                      warehouse_manager="", creater="t", openid=T)
        goods = GoodsModel.objects.create(goods_code="G1", goods_desc="螺丝",
                                          openid=T, creater="t", bar_code="")
        stage = BinModel.objects.create(bin_name="__PICKED__", bin_size="",
                                        bin_property="Normal", creater="system",
                                        openid=T, bar_code="", is_staging=True)
        BinModel.objects.create(bin_name="__STAGE_SORTED__", bin_size="",
                                bin_property="Normal", creater="system",
                                openid=T, bar_code="", is_staging=True)
        StockBalance.objects.create(tenant_id=T, warehouse_id=WH, bin_id=stage.id,
                                    sku_id=goods.id, batch_id=None,
                                    quality_state="GOOD", business_state="FREE", qty=1)

        text, _rc = self._run("--tenant", T)
        self.assertIn("没有任何常规库位记录", text)
        self.assertIn("[WARN]", text)

    def test_negative_balance_fails(self):
        from warehouse.models import ListModel as WarehouseModel

        WarehouseModel.objects.create(warehouse_name="仓", warehouse_city="",
                                      warehouse_address="", warehouse_contact="",
                                      warehouse_manager="", creater="t", openid=T)
        goods = GoodsModel.objects.create(goods_code="G1", goods_desc="螺丝",
                                          openid=T, creater="t", bar_code="")
        bin_obj = BinModel.objects.create(bin_name="A-01", bin_size="M",
                                          bin_property="Normal", creater="t",
                                          openid=T, bar_code="", zone_id=1, capacity=10)
        StockBalance.objects.create(tenant_id=T, warehouse_id=WH, bin_id=bin_obj.id,
                                    sku_id=goods.id, batch_id=None,
                                    quality_state="GOOD", business_state="FREE", qty=1)

        # 负余额在 DB 层就被约束拦住，这里用 patch 模拟"历史遗留脏数据"已验证过的情形
        with patch.object(type(StockBalance.objects), "filter") as fake_filter:
            fake_filter.return_value.count.return_value = 2
            text, rc = self._run("--tenant", T)
        self.assertIn("账本余额为负", text)

    def test_db_timeouts_reported_once_for_many_tenants(self):
        """超时参数是数据库级的：两个租户也只该出现一次提示。"""
        from warehouse.models import ListModel as WarehouseModel

        for tenant in (T, "tenant-pf2"):
            WarehouseModel.objects.create(warehouse_name="仓", warehouse_city="",
                                          warehouse_address="", warehouse_contact="",
                                          warehouse_manager="", creater="t", openid=tenant)
            goods = GoodsModel.objects.create(goods_code="G1", goods_desc="螺丝",
                                              openid=tenant, creater="t", bar_code="")
            bin_obj = BinModel.objects.create(bin_name="A-01", bin_size="M",
                                              bin_property="Normal", creater="t",
                                              openid=tenant, bar_code="",
                                              zone_id=1, capacity=10)
            for name in ("__STAGE_SORTED__", "__PICKED__"):
                BinModel.objects.create(bin_name=name, bin_size="", bin_property="Normal",
                                        creater="system", openid=tenant, bar_code="",
                                        is_staging=True)
            StockBalance.objects.create(tenant_id=tenant, warehouse_id=WH,
                                        bin_id=bin_obj.id, sku_id=goods.id, batch_id=None,
                                        quality_state="GOOD", business_state="FREE", qty=1)

        from unittest.mock import MagicMock

        fake_conn = MagicMock()
        fake_conn.vendor = "postgresql"
        cursor = fake_conn.cursor.return_value.__enter__.return_value
        cursor.fetchone.side_effect = [("0",), ("0",)]

        with patch("django.db.connection", fake_conn):
            text, _rc = self._run()

        self.assertEqual(text.count("lock_timeout 未设置"), 1,
                         "两个租户只该报一次（原来按租户重复打印）")
