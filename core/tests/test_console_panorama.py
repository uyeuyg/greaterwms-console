"""全景台与对话：租户隔离、回收站恢复规则、对话给依据、备份只读。

重点不是"接口返回 200"，而是三件容易出错的事：

1. **租户隔离**：任何一眼看到别家的数，都算事故；
2. **回收站恢复边界**：只有"无明细的草稿"可恢复，有明细必须拒绝并给原因；
3. **对话不猜**：查不到就说查不到，答案要能指出依据（哪张表哪个字段）。
"""

import json

from asn.models import AsnDetailModel, AsnListModel
from core.models import AiAgent, OpsLog
from django.test import TestCase
from rest_framework.test import APIClient
from stock.models import StockListModel
from userprofile.models import Users as UsersModel

A = "tenant-pan-a"
B = "tenant-pan-b"


class ConsolePanoramaTest(TestCase):
    def setUp(self):
        for idx, tenant in enumerate((A, B), start=1):
            UsersModel.objects.create(openid=tenant, name=tenant, appid="wx",
                                      t_code="t", ip="1")
            StockListModel.objects.create(
                goods_code="G1", goods_desc="螺丝", openid=tenant,
                onhand_stock=10, can_order_stock=8, asn_stock=2, dn_stock=1,
            )
            AsnListModel.objects.create(openid=tenant, asn_code=f"ASN-{idx}",
                                        asn_status=1, supplier="S1", creater="t",
                                        bar_code="")
        # A：一张无明细草稿（可恢复）+ 一张有明细（不可恢复），都在回收站
        AsnListModel.objects.create(openid=A, asn_code="ASN-EMPTY", asn_status=1,
                                    supplier="S1", creater="t", bar_code="",
                                    is_delete=True)
        AsnListModel.objects.create(openid=A, asn_code="ASN-WITHLINE", asn_status=3,
                                    supplier="S1", creater="t", bar_code="",
                                    is_delete=True)
        AsnDetailModel.objects.create(openid=A, asn_code="ASN-WITHLINE", asn_status=3,
                                      supplier="S1", goods_code="G1", goods_qty=5,
                                      creater="t")

    # ---------- 工具 ----------
    def _get(self, path, token=A):
        r = APIClient().get(path, HTTP_TOKEN=token)
        return r.status_code, r.json()

    def _post(self, path, body, token=A):
        r = APIClient().post(path, data=json.dumps(body),
                             content_type="application/json", HTTP_TOKEN=token)
        return r.status_code, r.json()

    # ---------- 概览 / 单据 / 库存 ----------
    def test_overview_is_tenant_scoped(self):
        _, body = self._get("/ai/api/overview/", token=A)
        self.assertEqual(body["stock"]["skus"], 1)
        self.assertEqual(body["stock"]["onhand"], 10)
        self.assertEqual(body["docs"]["recycle"], 2)
        _, body_b = self._get("/ai/api/overview/", token=B)
        self.assertEqual(body_b["docs"]["recycle"], 0, "B 的回收站不能被 A 的删除影响")
        self.assertEqual(body_b["stock"]["onhand"], 10)

    def test_docs_show_status_text_and_scope(self):
        _, body = self._get("/ai/api/docs/?type=asn", token=A)
        codes = [r["code"] for r in body["results"]]
        self.assertIn("ASN-1", codes)
        self.assertNotIn("ASN-2", codes, "看不到 B 的单据")
        self.assertNotIn("ASN-EMPTY", codes, "已删除的不在正常列表里")
        self.assertEqual(body["results"][0]["status_text"], "新建（明细待确认）")

    def test_stock_lists_quantities(self):
        _, body = self._get("/ai/api/stock/?q=G1", token=A)
        self.assertEqual(body["count"], 1)
        row = body["results"][0]
        self.assertEqual((row["onhand"], row["available"], row["in_transit"],
                          row["allocated"]), (10, 8, 2, 1))

    # ---------- 回收站 ----------
    def test_recycle_marks_restorable_only_for_empty_drafts(self):
        _, body = self._get("/ai/api/recycle/", token=A)
        flags = {r["code"]: r["restorable"] for r in body["results"]}
        self.assertTrue(flags["ASN-EMPTY"], "无明细草稿应可恢复")
        self.assertFalse(flags["ASN-WITHLINE"], "有明细的单据不能直接恢复")

    def test_restore_empty_draft_works_and_is_logged(self):
        _, body = self._post("/ai/api/recycle/restore/",
                             {"type": "asn", "code": "ASN-EMPTY", "by": "1"})
        self.assertTrue(body.get("restored"))
        self.assertFalse(AsnListModel.objects.get(openid=A, asn_code="ASN-EMPTY").is_delete)
        self.assertTrue(OpsLog.objects.filter(tenant_id=A, action="manual_fix",
                                              note__contains="回收站").exists(),
                        "恢复要留痕：谁在什么时候恢复的")

    def test_restore_with_lines_is_refused_with_reason(self):
        _, body = self._post("/ai/api/recycle/restore/",
                             {"type": "asn", "code": "ASN-WITHLINE", "by": "1"})
        self.assertEqual(body.get("status_code"), 409)
        self.assertIn("有明细", body["detail"])
        self.assertTrue(AsnListModel.objects.get(openid=A, asn_code="ASN-WITHLINE").is_delete,
                        "拒绝后必须保持删除状态")

    def test_ai_cannot_restore(self):
        _, body = self._post("/ai/api/recycle/restore/",
                             {"type": "asn", "code": "ASN-EMPTY", "by": "ai:rules-v1"})
        self.assertEqual(body.get("status_code"), 403)
        self.assertTrue(AsnListModel.objects.get(openid=A, asn_code="ASN-EMPTY").is_delete)

    def test_cross_tenant_restore_is_404(self):
        _, body = self._post("/ai/api/recycle/restore/",
                             {"type": "asn", "code": "ASN-EMPTY", "by": "1"}, token=B)
        self.assertEqual(body.get("status_code"), 404)

    # ---------- 备份只读 ----------
    def test_backup_is_read_only(self):
        OpsLog.objects.create(tenant_id=A, action="cutover", operator_id="1", note="切换")
        _, body = self._get("/ai/api/backup/", token=A)
        self.assertIn("runbook", body["policy"])
        self.assertEqual(body["count"], 1)
        # 没有写入口：POST 必须被拒
        r = APIClient().post("/ai/api/backup/", data="{}",
                             content_type="application/json", HTTP_TOKEN=A)
        self.assertEqual(r.status_code, 405, "备份接口不允许写")

    # ---------- 对话 ----------
    def test_chat_stock_answers_with_evidence(self):
        _, body = self._post("/ai/api/chat/", {"text": "查库存 G1"})
        self.assertIn("在库 10", body["reply"])
        self.assertTrue(any("onhand" in e for e in body["evidence"]))

    def test_chat_unknown_goods_says_not_found(self):
        _, body = self._post("/ai/api/chat/", {"text": "查库存 NOPE"})
        self.assertIn("没查到", body["reply"])

    def test_chat_doc_status(self):
        _, body = self._post("/ai/api/chat/", {"text": "查单据 ASN-1"})
        self.assertIn("新建", body["reply"])

    def test_chat_recycle_summary(self):
        _, body = self._post("/ai/api/chat/", {"text": "回收站"})
        self.assertIn("可安全恢复", body["reply"])
        self.assertIn("ASN-EMPTY", body["reply"] + "".join(body["evidence"]))

    def test_chat_refuses_to_guess(self):
        _, body = self._post("/ai/api/chat/", {"text": "今天天气怎么样"})
        self.assertIn("不猜", body["reply"])
        self.assertEqual(body["evidence"], [], "猜不出来就不要编依据")

    def test_overview_has_status_distribution_and_recycle_split(self):
        _, body = self._get("/ai/api/overview/", token=A)
        docs = body["docs"]
        self.assertEqual(docs["recycle"], 2)
        self.assertEqual(docs["recycle_restorable"], 1, "一张无明细草稿可恢复")
        self.assertEqual(docs["recycle_blocked"], 1, "一张有明细不可恢复")
        dist = docs["asn_by_status"]
        self.assertTrue(dist, "应给出单据状态分布")
        # 分布里的每一项都要有可读标签，前端不自己编状态名
        for item in dist:
            self.assertIn("label", item)
            self.assertNotEqual(item["label"], "未知")

    def test_logs_can_filter_by_action(self):
        OpsLog.objects.create(tenant_id=A, action="cutover", operator_id="1", note="x")
        OpsLog.objects.create(tenant_id=A, action="ai_denied", operator_id="ai:a",
                              note="y")
        _, body = self._get("/ai/api/logs/?action=cutover", token=A)
        self.assertEqual([r["action"] for r in body["results"]], ["cutover"])

    def test_freeform_with_code_not_swallowed_by_status_query(self):
        """带单号的自然语言命令不能被"查单据状态"分支截走（否则到不了规则命令/模型）。"""
        _, body = self._post("/ai/api/chat/", {"text": "帮我把入库单 ASN-1 开始分拣"})
        self.assertNotIn("当前：", body["reply"], "不应被当成状态查询")
        self.assertIn("不猜", body["reply"])  # 无模型时落到"不猜"，而不是假装查到了状态

    def test_bare_code_still_returns_status(self):
        _, body = self._post("/ai/api/chat/", {"text": "ASN-1"})
        self.assertIn("新建", body["reply"])


    def _post_raw(self, path, raw):
        r = self.client.post(path, data=raw, content_type="application/json", HTTP_TOKEN=A)
        return r.status_code, r.json()

    def test_docs_bad_limit_does_not_500(self):
        st, body = self._get("/ai/api/docs/?type=asn&limit=abc", token=A)
        self.assertEqual(st, 200)
        self.assertIn("results", body)

    def test_non_object_json_body_is_400_not_500(self):
        for path in ("/ai/api/chat/", "/ai/api/recycle/restore/", "/ai/api/recycle/copy/"):
            st, body = self._post_raw(path, "[]")
            self.assertEqual(st, 200, path)
            self.assertEqual(body.get("status_code"), 400, f"{path} -> {body}")

    def test_negative_limit_is_clamped_not_500(self):
        st, body = self._get("/ai/api/docs/?type=asn&limit=-1", token=A)
        self.assertEqual(st, 200)
        st, body = self._get("/ai/api/logs/?limit=-5", token=A)
        self.assertEqual(st, 200)

    def test_missing_token_is_403_json_not_500(self):
        r = self.client.get("/ai/api/overview/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json().get("status_code"), 403)

    def test_docs_unknown_type_is_400(self):
        st, body = self._get("/ai/api/docs/?type=zzz", token=A)
        self.assertEqual(st, 200)
        self.assertEqual(body.get("status_code"), 400)
