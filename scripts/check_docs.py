#!/usr/bin/env python
"""文档与实现一致性检查（可机器验证的那部分）。

背景：项目规矩是「要求 / 规范 / 文档之间不一致必须先停下来列给用户确认」。
人记不住所有细节，所以把**能机器判定的不一致**做成门禁：

1. 领域状态与事件：`domain/documents.py` 里的每个状态键、每个事件名，
   必须出现在 `docs/architecture/01-state-machine.md`；
2. 设计文档引用：`README.md` 中提到 `docs/architecture/*.md` 的路径必须真实存在；
3. 库位主数据：`binset` 新增的 5 个策略字段必须在 `02-stock-ledger.md` 里有说明；
4. 代码里不得留 TODO / FIXME / XXX：没做完的事要么做完，要么进文档台账，
   不许在代码里埋雷（这是"屎山"的典型起点）。

用法：python scripts/check_docs.py    （退出码 0=通过，1=有不一致）
"""

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DOCS = ROOT / "docs" / "architecture"
STATE_DOC = DOCS / "01-state-machine.md"
LEDGER_DOC = DOCS / "02-stock-ledger.md"
README = DOCS / "README.md"

STRATEGY_BIN_FIELDS = ("zone_id", "capacity", "is_pick_face", "is_staging", "distance_rank")
SCANNED_DIRS = ("domain", "inventory", "core")
BAD_MARKERS = re.compile(r"\b(TODO|FIXME|XXX)\b")


def _read(path: pathlib.Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def check_states_and_events() -> list[str]:
    from domain.documents import ASN_EVENTS, DN_EVENTS, AsnState, DnState

    doc = _read(STATE_DOC)
    failures = []
    if not doc:
        return [f"缺少状态机文档：{STATE_DOC}"]

    for enum_cls, label in ((AsnState, "ASN"), (DnState, "DN")):
        for state in enum_cls:
            if state.key not in doc:
                failures.append(f"{label} 状态 {state.key}({state.legacy_code}) 未在 01 文档中出现")
    for event in sorted(ASN_EVENTS | DN_EVENTS):
        if event not in doc:
            failures.append(f"事件 {event} 未在 01 文档中出现")
    return failures


def check_referenced_docs() -> list[str]:
    readme = _read(README)
    failures = []
    for rel in sorted(set(re.findall(r"`(\d{2}-[a-z-]+\.md)`", readme))):
        if not (DOCS / rel).exists():
            failures.append(f"README 引用了不存在的文档：{rel}")
    for name in ("01-state-machine.md", "02-stock-ledger.md"):
        if not (DOCS / name).exists():
            failures.append(f"缺少文档：{name}")
    return failures


def check_bin_fields_documented() -> list[str]:
    ledger = _read(LEDGER_DOC)
    failures = []
    for field in STRATEGY_BIN_FIELDS:
        if field not in ledger:
            failures.append(f"库位字段 {field} 未在 02-stock-ledger.md 中说明")
    return failures


def check_no_markers() -> list[str]:
    failures = []
    for d in SCANNED_DIRS:
        for path in (ROOT / d).rglob("*.py"):
            if "migrations" in path.parts:
                continue
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if BAD_MARKERS.search(line):
                    failures.append(f"{path.relative_to(ROOT)}:{lineno} 残留 TODO/FIXME")
    return failures


# 反引号里的文件路径（限定扩展名，避免命中代码标识符/命令）
REF_PATH = re.compile(r"`([A-Za-z0-9_./-]+\.(?:py|sh|md|yml|json))`")

# 文档可能引用仓库外的记忆文件（memory/records 在上一级）
PATH_ROOTS = (ROOT, ROOT.parent)


def check_referenced_paths() -> list[str]:
    """文档里以反引号引用的文件路径必须真实存在（两个根目录任一命中即可）。

    为什么需要：曾把 `memory/records/engineering/x.md` 写成 `engineering/x.md`——
    文件在、内容对，只有前缀少了一层；人眼看着像对的，机器一查就知道。
    """
    # 只扫仓库内的 docs/：这里的路径都应是仓库相对路径，写错即找不到。
    # memory/records 里的文档习惯写裸文件名（靠上下文理解），扫了全是假阳性——
    # 假阳性会让人把这个检查关掉，比没有检查更糟。
    doc_files = list((ROOT / "docs").rglob("*.md"))

    failures = []
    for doc in doc_files:
        text = doc.read_text(encoding="utf-8")
        for rel in sorted(set(REF_PATH.findall(text))):
            if rel.startswith("/") or "..." in rel or "{" in rel:
                continue
            if "/" not in rel:
                continue          # 裸文件名：无法判定相对谁，跳过
            bases = (ROOT, ROOT.parent, doc.parent)
            if any((base / rel).exists() for base in bases):
                continue
            failures.append(
                f"{doc.relative_to(ROOT)} 引用了不存在的路径：{rel}"
            )
    return failures


def main() -> int:
    checks = [
        ("状态与事件已文档化", check_states_and_events),
        ("文档引用有效", check_referenced_docs),
        ("文中路径真实存在", check_referenced_paths),
        ("库位字段已文档化", check_bin_fields_documented),
        ("代码无 TODO/FIXME", check_no_markers),
    ]
    all_failures: list[str] = []
    for name, fn in checks:
        try:
            failures = fn()
        except Exception as exc:  # 检查器自身出错也算失败，不许静默通过
            failures = [f"检查器异常：{exc!r}"]
        status = "OK" if not failures else f"FAIL({len(failures)})"
        print(f"[{status}] {name}")
        all_failures.extend(failures)

    if all_failures:
        print("\n不一致清单：")
        for f in all_failures:
            print("  - " + f)
        return 1
    print("\nDOCS_CONSISTENT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
