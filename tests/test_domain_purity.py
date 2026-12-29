"""领域层纯净性检查：domain 包不得依赖框架、网络、宿主机。

这不是风格洁癖：领域层一旦 import Django，单测就必须拖起数据库，
"改一行跑一遍"的成本会让人放弃测试，最后又变成屎山。
"""

import pathlib
import re
import unittest

DOMAIN_DIR = pathlib.Path(__file__).resolve().parent.parent / "domain"
FORBIDDEN = re.compile(
    r"^\s*(?:import|from)\s+(django|rest_framework|requests|httpx|socket|subprocess|psycopg)\b"
)


class DomainPurityTest(unittest.TestCase):
    def test_no_forbidden_imports(self):
        offenders = []
        for path in sorted(DOMAIN_DIR.glob("*.py")):
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if FORBIDDEN.match(line):
                    offenders.append(f"{path.name}:{lineno}: {line.strip()}")
        self.assertEqual(offenders, [], "领域层出现框架/网络依赖：" + "; ".join(offenders))

    def test_domain_files_exist(self):
        names = {p.name for p in DOMAIN_DIR.glob("*.py")}
        for required in ("documents.py", "machine.py", "errors.py", "audit.py"):
            self.assertIn(required, names)


if __name__ == "__main__":
    unittest.main()
