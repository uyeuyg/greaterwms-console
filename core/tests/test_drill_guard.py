"""演练目标库的校验：会写数据/故意制造差异的脚本，不能随手指到业务库。

`seed` 造数据、`drift` 故意篡改旧表——这两个动作落在业务库上就是事故。
原来唯一的保护是"操作人自己别填错"，以及一句"必须指定库名"。

现在 `validate_target` 做三件事：
1. 没指定 -> 给出可直接照抄的两行命令（createdb + 带环境变量运行）；
2. 名字是业务库/系统库（wms/postgres/template*） -> 拒绝；
3. 名字不像演练库（不含 drill/probe/test/tmp）-> 拒绝，除非显式 `WMS_DRILL_ALLOW_ANY=1`。

做成纯函数的意义：不需要启动 Django 就能测，且两个演练脚本共用同一套规则
（rollback_drill 原来还各自复制了一份引导逻辑）。
"""

import importlib.util
import pathlib

from django.test import TestCase

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _load_drill_env():
    spec = importlib.util.spec_from_file_location(
        "drill_env_under_test", ROOT / "scripts" / "drill_env.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DrillTargetGuardTest(TestCase):
    def setUp(self):
        self.env = _load_drill_env()

    def test_missing_db_gives_copyable_instructions(self):
        with self.assertRaises(SystemExit) as ctx:
            self.env.validate_target("")
        msg = str(ctx.exception)
        self.assertIn("createdb", msg, "要给出可直接照抄的建库命令")
        self.assertIn("WMS_DRILL_DB", msg, "要给出设置环境变量的样子")
        self.assertIn("演练中止", msg)

    def test_business_db_names_are_refused(self):
        for name in ("wms", "postgres", "TEMPLATE1"):
            with self.assertRaises(SystemExit) as ctx:
                self.env.validate_target(name)
            self.assertIn("业务库", str(ctx.exception))

    def test_unfamiliar_name_needs_explicit_opt_in(self):
        with self.assertRaises(SystemExit) as ctx:
            self.env.validate_target("some_other_db")
        self.assertIn("WMS_DRILL_ALLOW_ANY", str(ctx.exception))

    def test_drill_like_names_pass(self):
        # 这几个是仓库里真实在用的演练库名（verify_flow / verify_rollback）。
        # 收紧标记时若把它们挡在外面，验收会当场失败——这正是想要的提醒。
        for name in ("wms_flow_probe", "wms_drill", "test_x", "tmp_abc",
                     "wms_rollback_src", "wms_rollback_dst"):
            self.assertEqual(self.env.validate_target(name), name)

    def test_opt_in_allows_other_names(self):
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {"WMS_DRILL_ALLOW_ANY": "1"}):
            self.assertEqual(self.env.validate_target("some_other_db"), "some_other_db")


class DbErrorExplainTest(TestCase):
    def setUp(self):
        self.env = _load_drill_env()

    def _msg(self, raw):
        return self.env.explain_db_error(RuntimeError(raw), "wms_flow_probe")

    def test_missing_database_points_to_createdb(self):
        msg = self._msg('database "wms_flow_probe" does not exist')
        self.assertIn("createdb", msg)
        self.assertIn("WMS_DRILL_DB=wms_flow_probe", msg)

    def test_server_down_points_to_checks(self):
        msg = self._msg("could not connect to server: No such file or directory")
        self.assertIn("pg_isready", msg)
        self.assertIn("service postgresql status", msg)

    def test_auth_failure_suggests_sudo_postgres(self):
        msg = self._msg('FATAL:  password authentication failed for user "postgres"')
        self.assertIn("sudo -u postgres", msg)

    def test_unknown_error_keeps_raw_text(self):
        msg = self._msg("something odd happened")
        self.assertIn("原始错误", msg)
        self.assertIn("something odd happened", msg)

    def test_every_message_marks_drill_abort(self):
        for raw in ('database "x" does not exist', "connection refused", "boom"):
            self.assertIn("演练中止", self._msg(raw))
