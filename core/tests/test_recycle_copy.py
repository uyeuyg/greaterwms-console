"""回收站「复制为新草稿」与备份只读列表。

守三件：
1. 复制走接口：新单号、新单状态 1、明细逐行复制、**计数随之同步**（不是 ORM 硬塞）；
2. 复制必须人（by 不能是 ai:）；原单留在回收站不动；
3. 备份只列出目录文件，仍然没有写入口（POST 405）。
"""

import json
import os
import tempfile

from core.ai.operator import AiOperator
from core.ai.policy import register_agent
from core.models import OpsLog
from core.tests.test_ai_operator_inbound import DrfHttpClient
from asn.models import AsnDetailModel, AsnListModel
from django.test import TestCase
from goods.models import ListModel as GoodsModel
from rest_framework.test import APIClient
from staff.models import ListModel as StaffModel
from stock.models import StockListModel
from supplier.models import ListModel as SupplierModel
from userprofile.models import Users as UsersModel
from warehouse.models import ListModel as WarehouseModel

TENANT = "tenant-copy"
AGENT = "rules-v1"
STAFF = 1


class RecycleCopyTest(TestCase):
    def setUp(self):
        WarehouseModel.objects.create(warehouse_name="仓", warehouse_city="",
                                      warehouse_address="", warehouse_contact="",
                                      warehouse_manager="", creater="t", openid=TENANT)
        UsersModel.objects.create(openid=TENANT, name="张三", appid="wx", t_code="t", ip="1")
        StaffModel.objects.create(id=STAFF, staff_name="张三", staff_type="普通", openid=TENANT)
        SupplierModel.objects.create(supplier_name="S1", openid=TENANT, creater="t")
        GoodsModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT,
                                  creater="t", bar_code="", goods_weight=1, unit_volume=1,
                                  goods_price=10, goods_cost=8)
        StockListModel.objects.create(goods_code="G1", goods_desc="螺丝", openid=TENANT)
        register_agent(tenant_id=TENANT, agent_id=AGENT, full_access=True)
        self.client = APIClient()
        self.ai = AiOperator(client=DrfHttpClient(TENANT, str(STAFF)),
                             tenant_id=TENANT, agent_id=AGENT, staff_id=STAFF)

    def _soft_deleted_asn_with_lines(self, code="ASN-COPY-1"):
        self.ai.create_asn({"asn_code": code, "supplier": "S1", "asn_status": 1,
                            "bar_code": "x", "creater": "t"}, custom_code=code)
        self.ai.add_lines({"asn_code": code, "supplier": "S1",
                           "goods_code": ["G1"], "goods_qty": [5]})
        AsnListModel.objects.filter(openid=TENANT, asn_code=code).update(is_delete=True)
        AsnDetailModel.objects.filter(openid=TENANT, asn_code=code).update(is_delete=True)
        return code

    def _post(self, path, body):
        r = self.client.post(path, data=json.dumps(body), content_type="application/json",
                             HTTP_TOKEN=TENANT, HTTP_OPERATOR=str(STAFF))
        return r.json()

    def test_recycle_list_marks_copyable(self):
        code = self._soft_deleted_asn_with_lines()
        r = self.client.get("/ai/api/recycle/", HTTP_TOKEN=TENANT)
        row = next(x for x in r.json()["results"] if x["code"] == code)
        self.assertFalse(row["restorable"])
        self.assertTrue(row["copyable"])

    def test_copy_creates_new_draft_with_lines_and_counters(self):
        code = self._soft_deleted_asn_with_lines("ASN-COPY-2")
        before_asn = int(StockListModel.objects.get(openid=TENANT, goods_code="G1").asn_stock or 0)
        body = self._post("/ai/api/recycle/copy/", {"type": "asn", "code": code, "by": str(STAFF)})
        self.assertTrue(body.get("new_code"), body)
        new_code = body["new_code"]
        self.assertNotEqual(new_code, code, "必须新单号，不能复用旧号")
        self.assertEqual(body["lines"], 1)

        new_doc = AsnListModel.objects.get(openid=TENANT, asn_code=new_code)
        self.assertFalse(new_doc.is_delete)
        self.assertEqual(int(new_doc.asn_status), 1, "新单从草稿(1)开始")
        self.assertTrue(AsnDetailModel.objects.filter(openid=TENANT, asn_code=new_code,
                                                      goods_code="G1", goods_qty=5,
                                                      is_delete=False).exists())
        after_asn = int(StockListModel.objects.get(openid=TENANT, goods_code="G1").asn_stock or 0)
        self.assertEqual(after_asn, before_asn + 5, "走接口复制必须同步旧计数")
        # 原单仍在回收站
        self.assertTrue(AsnListModel.objects.get(openid=TENANT, asn_code=code).is_delete)
        self.assertTrue(OpsLog.objects.filter(tenant_id=TENANT, action="manual_fix",
                                              note__contains="回收站复制为新草稿").exists())

    def test_ai_cannot_copy(self):
        code = self._soft_deleted_asn_with_lines("ASN-COPY-3")
        body = self._post("/ai/api/recycle/copy/", {"type": "asn", "code": code,
                                                    "by": "ai:rules-v1"})
        self.assertEqual(body.get("status_code"), 403)

    def test_backup_lists_files_readonly(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "wms-20261215.dump"), "wb").write(b"x" * 2048)
            old = os.environ.get("WMS_BACKUP_DIR")
            os.environ["WMS_BACKUP_DIR"] = d
            try:
                r = self.client.get("/ai/api/backup/", HTTP_TOKEN=TENANT).json()
                self.assertEqual(len(r["files"]), 1)
                self.assertEqual(r["files"][0]["name"], "wms-20261215.dump")
                self.assertEqual(r["files"][0]["size"], 2048)
                self.assertIn("不提供按钮", r["policy"])
                post = self.client.post("/ai/api/backup/", data="{}",
                                        content_type="application/json", HTTP_TOKEN=TENANT)
                self.assertEqual(post.status_code, 405, "备份接口仍然不允许写")
            finally:
                if old is None:
                    os.environ.pop("WMS_BACKUP_DIR", None)
                else:
                    os.environ["WMS_BACKUP_DIR"] = old

    def test_cleanup_new_doc_removes_orphan_header(self):
        """复制中途失败时的清理：必须真能把新单头删成 is_delete=True（防 NameError 回归）。"""
        from core.ai.inproc import InProcessHttp
        from core.recycle import _cleanup_new_doc
        code = "ASN-CLEAN-1"
        self.ai.create_asn({"asn_code": code, "supplier": "S1", "asn_status": 1,
                            "bar_code": "x", "creater": "t"}, custom_code=code)
        self.assertTrue(AsnListModel.objects.filter(openid=TENANT, asn_code=code,
                                                    is_delete=False).exists())
        _cleanup_new_doc(InProcessHttp(TENANT, str(STAFF)), "asn", code)
        self.assertTrue(AsnListModel.objects.filter(openid=TENANT, asn_code=code,
                                                    is_delete=True).exists())
