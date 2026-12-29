"""seed_sim_company：模拟企业仓种子命令——状态覆盖 + 可重复执行不炸。"""

from core.models import AiAgent, OpsLog
from django.core.management import call_command
from django.test import TestCase
from asn.models import AsnListModel
from dn.models import DnListModel, PickingListModel
from goods.models import ListModel as Goods
from stock.models import StockListModel

T = "sim_co"


class SeedSimCompanyTest(TestCase):
    def test_states_and_idempotent(self):
        call_command("seed_sim_company")
        call_command("seed_sim_company")   # 再跑一次：已存在 → 跳过，不报错不覆盖

        self.assertEqual(Goods.objects.filter(openid=T).count(), 12)
        self.assertEqual(StockListModel.objects.filter(openid=T).count(), 12)

        asns = AsnListModel.objects.filter(openid=T, is_delete=False)
        self.assertEqual(asns.count(), 8)
        self.assertEqual(sorted(int(x) for x in asns.values_list("asn_status", flat=True)),
                         [1, 1, 2, 5, 5, 5, 5, 5])
        self.assertEqual(AsnListModel.objects.filter(openid=T, is_delete=True).count(), 2)

        dns = DnListModel.objects.filter(openid=T, is_delete=False)
        self.assertEqual(sorted(int(x) for x in dns.values_list("dn_status", flat=True)),
                         [1, 2, 3, 4, 5, 6, 9])     # 草稿/已下达/拣货中/已拣/已发运/已签收/已取消
        self.assertGreaterEqual(PickingListModel.objects.filter(openid=T).count(), 3)

        self.assertEqual(OpsLog.objects.filter(tenant_id=T, action="ai_action").count(), 2)
        agent = AiAgent.objects.get(tenant_id=T, agent_id="rules-v1")
        self.assertTrue(agent.full_access and agent.enabled)
