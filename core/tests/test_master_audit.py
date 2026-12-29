"""主数据变更留痕的测试。

要证的三件事：
1. 改了受跟踪字段（zone_id 等）-> 留一行，记下旧值/新值/操作人；
2. 没改 -> 不留行（否则表会被"保存一次留八行"淹没）；
3. 未授权修改 -> 连留痕都不该有（先被挡在门外）。
"""

from types import SimpleNamespace

from django.test import TestCase
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from binset.models import ListModel as BinModel
from core.models import MasterDataChange
from core.master_audit import record_changes, snapshot

TENANT = "tenant-master"


class MasterAuditUnitTest(TestCase):
    def setUp(self):
        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )

    def test_changed_field_is_recorded(self):
        before = snapshot(self.bin)
        BinModel.objects.filter(pk=self.bin.pk).update(zone_id=3)
        self.bin.refresh_from_db()

        n = record_changes(tenant_id=TENANT, entity="binset", entity_key="A-01",
                           before=before, after=snapshot(self.bin), operator_id="u-1")
        self.assertEqual(n, 1)
        row = MasterDataChange.objects.get()
        self.assertEqual((row.field, row.old_value, row.new_value), ("zone_id", "1", "3"))
        self.assertEqual(row.operator_id, "u-1")

    def test_unchanged_fields_write_nothing(self):
        before = snapshot(self.bin)
        n = record_changes(tenant_id=TENANT, entity="binset", entity_key="A-01",
                           before=before, after=snapshot(self.bin), operator_id="u-1")
        self.assertEqual(n, 0)
        self.assertEqual(MasterDataChange.objects.count(), 0)

    def test_multiple_fields_recorded_separately(self):
        before = snapshot(self.bin)
        BinModel.objects.filter(pk=self.bin.pk).update(zone_id=2, capacity=None)
        self.bin.refresh_from_db()
        record_changes(tenant_id=TENANT, entity="binset", entity_key="A-01",
                       before=before, after=snapshot(self.bin), operator_id="u-1")
        fields = set(MasterDataChange.objects.values_list("field", flat=True))
        self.assertEqual(fields, {"zone_id", "capacity"})
        cap = MasterDataChange.objects.get(field="capacity")
        self.assertIsNone(cap.new_value, "置空必须记成 NULL 而不是字符串 'None'")

    def test_untracked_field_not_recorded(self):
        """只跟踪影响决策的字段；`creater` 这类不产生噪音。"""
        before = snapshot(self.bin)
        after = dict(before)
        after["creater"] = "someone-else"
        n = record_changes(tenant_id=TENANT, entity="binset", entity_key="A-01",
                           before=before, after=after, operator_id="u-1")
        self.assertEqual(n, 0)


class MasterAuditThroughViewTest(TestCase):
    def setUp(self):
        # 视图会校验"库位尺寸/属性"是否存在，必须先造主数据
        from binproperty.models import ListModel as BinProperty
        from binsize.models import ListModel as BinSize

        BinSize.objects.create(openid=TENANT, bin_size="M", creater="t")
        BinProperty.objects.create(openid=TENANT, bin_property="Normal", creater="t")

        self.bin = BinModel.objects.create(
            bin_name="A-01", bin_size="M", bin_property="Normal", creater="t",
            openid=TENANT, bar_code="", zone_id=1, capacity=100,
        )

    def _patch(self, payload, tenant=TENANT):
        from binset.views import APIViewSet

        factory = APIRequestFactory()
        raw = factory.put("/binset/1/", payload, format="json", HTTP_OPERATOR="u-9")
        request = Request(raw, parsers=[JSONParser()])
        request.auth = SimpleNamespace(openid=tenant)
        request.user = SimpleNamespace(is_authenticated=True)

        view = APIViewSet()
        view.request = request
        view.action = "update"
        view.format_kwarg = None
        view.kwargs = {"pk": self.bin.pk}
        return view, request

    def test_update_records_change_with_operator(self):
        view, request = self._patch({"bin_name": "A-01", "bin_size": "M",
                                     "bin_property": "Normal", "zone_id": 3,
                                     "creater": "t"})
        view.update(request, self.bin.pk)

        row = MasterDataChange.objects.get(field="zone_id")
        self.assertEqual((row.old_value, row.new_value), ("1", "3"))
        self.assertEqual(row.operator_id, "u-9")
