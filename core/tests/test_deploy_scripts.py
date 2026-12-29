"""跨平台快速部署脚本存在性与关键约束（PKG=A 决策的可复核守卫）。"""

import pathlib

from django.test import TestCase

ROOT = pathlib.Path(__file__).resolve().parents[2]


class DeployScriptsTest(TestCase):
    def test_scripts_exist_and_documented(self):
        scripts = [
            "deploy/windows/start.bat",
            "deploy/linux/start.sh",
            "deploy/macos/start.sh",
            "deploy/docker/start.sh",
            "deploy/docker/start.bat",
            "deploy/docker/Dockerfile.console",
            "deploy/docker/docker-compose.console.yml",
            "docs/DEPLOY.md",
        ]
        for rel in scripts:
            self.assertTrue((ROOT / rel).exists(), f"缺少 {rel}")

    def test_windows_bat_is_ascii_crlf(self):
        for rel in ("deploy/windows/start.bat", "deploy/docker/start.bat"):
            raw = (ROOT / rel).read_bytes()
            self.assertTrue(all(b < 128 for b in raw), f"{rel} 含非 ASCII 字节")
            self.assertEqual(raw.count(b"\n"), raw.count(b"\r\n"), f"{rel} 不是纯 CRLF")

    def test_shell_scripts_have_core_steps(self):
        for rel in ("deploy/linux/start.sh", "deploy/macos/start.sh", "deploy/docker/start.sh"):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("#!/usr/bin/env sh", txt)
        for rel in ("deploy/linux/start.sh", "deploy/macos/start.sh"):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            for step in ("pip install -r requirements.txt", "manage.py migrate",
                         "seed_console", "seed_sim_company", "runserver 0.0.0.0:8000"):
                self.assertIn(step, txt, f"{rel} 缺少 {step}")

    def test_deploy_doc_has_all_three_os(self):
        txt = (ROOT / "docs/DEPLOY.md").read_text(encoding="utf-8")
        for name in ("Windows", "Linux", "macOS", "Docker"):
            self.assertIn(name, txt)
