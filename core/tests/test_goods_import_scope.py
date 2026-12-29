"""商品导入（Excel/CSV）的租户隔离与原子性。

缺陷（修复前实测设计）：
    goodsunit.objects.all().delete()   # 另外 6 张主数据表同样
这些表按 `openid` 隔离，`.all()` 会把**所有租户**的单位/分类/品牌/颜色/形状/规格/产地
连同 `init_data` 默认数据一起删掉。A 租户导入一个商品文件，B 租户的下拉就空了。

本文件守两条：
1. 导入只清当前租户的目录，别的租户与 init_data 必须原样保留；
2. 导入中途失败要整段回滚（不能停在"目录已清空"的状态）。
"""

import io
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
from customer.models import ListModel as CustomerModel  # noqa: F401  (保持与其他导入测试一致)
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from goods.files import cn_data_header
from goodscolor.models import ListModel as GoodsColor
from goodsunit.models import ListModel as GoodsUnit
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory
from staff.models import ListModel as StaffModel
from uploadfile.views import GoodlistfileViewSet

A = "tenant-import-a"
B = "tenant-import-b"


def _csv_bytes(codes):
    header = list(cn_data_header().values())[:17]
    rows = []
    for code in codes:
        row = [code, "描述", "供应商", 1, 1, 1, 1, 1, "个", "类别", "品牌", "红", "方", "规格", "产地", 8, 10]
        rows.append(row)
    df = pd.DataFrame(rows, columns=header)
    buf = io.StringIO()
    df.to_csv(buf, index=False)
    return buf.getvalue().encode("utf-8")


class GoodsImportTenantScopeTest(TestCase):
    def setUp(self):
        StaffModel.objects.create(id=1, staff_name="张三", staff_type="普通", openid=A)
        GoodsUnit.objects.create(goods_unit="A-旧单位", openid=A, creater="t")
        GoodsUnit.objects.create(goods_unit="B-单位", openid=B, creater="t")
        GoodsUnit.objects.create(goods_unit="默认单位", openid="init_data", creater="t")

    def _post(self, payload_bytes, name="goods.csv"):
        factory = APIRequestFactory()
        upload = SimpleUploadedFile(name, payload_bytes, content_type="text/csv")
        raw = factory.post("/uploadfile/goods/", {"file": upload}, format="multipart",
                          HTTP_OPERATOR="1", HTTP_LANGUAGE="zh-hans")
        request = Request(raw, parsers=[JSONParser(), MultiPartParser()])
        request.auth = SimpleNamespace(openid=A)
        request.user = SimpleNamespace(is_authenticated=True)
        view = GoodlistfileViewSet()
        view.request = request
        view.action = "post"
        view.format_kwarg = None
        view.kwargs = {}
        return view, request

    def test_import_keeps_other_tenants_and_init_data(self):
        view, request = self._post(_csv_bytes(["GA-1", "GA-2"]))
        view.post(request)

        units_a = set(GoodsUnit.objects.filter(openid=A).values_list("goods_unit", flat=True))
        units_b = set(GoodsUnit.objects.filter(openid=B).values_list("goods_unit", flat=True))
        units_init = set(
            GoodsUnit.objects.filter(openid="init_data").values_list("goods_unit", flat=True)
        )

        self.assertNotIn("A-旧单位", units_a, "本租户的旧目录应被替换")
        self.assertIn("个", units_a, "新导入的单位应写入本租户")
        self.assertEqual(units_b, {"B-单位"}, "别的租户的主数据不得被动")
        self.assertEqual(units_init, {"默认单位"}, "init_data 默认数据不得被删")

    def test_failed_import_rolls_back(self):
        view, request = self._post(_csv_bytes(["GA-1", "GA-2"]))

        # 第 2 行校验失败：删除已经发生，必须整段回滚
        with patch("uploadfile.views.data_validate",
                   side_effect=[None, ValueError("模拟第 2 行校验失败")]):
            with self.assertRaises(ValueError):
                view.post(request)

        units_a = set(GoodsUnit.objects.filter(openid=A).values_list("goods_unit", flat=True))
        self.assertIn("A-旧单位", units_a, "失败后必须回滚，旧目录仍在")
        self.assertIn("默认单位",
                      set(GoodsUnit.objects.filter(openid="init_data")
                          .values_list("goods_unit", flat=True)))
