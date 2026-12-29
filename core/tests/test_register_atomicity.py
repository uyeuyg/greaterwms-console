"""注册流程的原子性：中途失败不得留下"半个租户"。

手法：在接近末尾的 `goodsspecs.objects.bulk_create` 抛错（此时 User / Users / staff /
company / warehouse / binset 等都已创建），要求**全部回滚**。
同时把 `os.makedirs` 打成空操作，避免测试在仓库目录里留下媒体目录。
"""

import json
from unittest.mock import Mock, patch

from company.models import ListModel as Company
from django.contrib.auth.models import User
from django.test import TestCase
from goodsspecs.models import ListModel as SpecsModel
from staff.models import ListModel as StaffModel
from userprofile.models import Users
from userregister.views import register
from warehouse.models import ListModel as WarehouseModel

TENANT_NAME = "新租户甲"


class RegisterAtomicityTest(TestCase):
    def _request(self):
        req = Mock()
        req.body = json.dumps({
            "name": TENANT_NAME, "password1": "abcd1234", "password2": "abcd1234",
        }).encode()
        req.method = "POST"
        req.META = {"REMOTE_ADDR": "127.0.0.1"}
        return req

    def test_failure_leaves_no_half_tenant(self):
        manager = Mock()
        manager.bulk_create.side_effect = RuntimeError("模拟注册中途失败")

        with patch("userregister.views.os.makedirs", return_value=None),                 patch("userregister.views.auth.login", return_value=None):
            with patch.object(SpecsModel, "objects", manager):
                with self.assertRaises(RuntimeError):
                    register(self._request())

        self.assertEqual(User.objects.filter(username=TENANT_NAME).count(), 0,
                         "Django 账号没回滚")
        self.assertEqual(Users.objects.filter(name=TENANT_NAME).count(), 0,
                         "Users 没回滚")
        self.assertEqual(StaffModel.objects.filter(staff_name=TENANT_NAME).count(), 0,
                         "staff 没回滚")
        self.assertEqual(Company.objects.filter(openid__isnull=False).count(), 0,
                         "company 没回滚")
        self.assertEqual(WarehouseModel.objects.count(), 0, "warehouse 没回滚")
