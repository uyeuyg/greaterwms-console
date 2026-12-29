"""seed_demo 管理命令：跑一次不报错、租户与演示数据落地、可重复执行。"""

from django.core.management import call_command
from django.test import TestCase
from goods.models import ListModel as Goods
from stock.models import StockListModel
from userprofile.models import Users


class SeedDemoTest(TestCase):
    def test_seed_demo_idempotent(self):
        call_command("seed_console")
        call_command("seed_console")  # 再来一次不炸
        self.assertTrue(Users.objects.filter(openid="console").exists())
        self.assertTrue(Goods.objects.filter(openid="console", goods_code="G1").exists())
        self.assertEqual(int(StockListModel.objects.get(openid="console",
                                                       goods_code="G1").onhand_stock), 5)
