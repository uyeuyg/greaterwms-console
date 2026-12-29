"""审计与流水的一致性：追责链是否闭合。

## 想回答的问题
- **每次库存变动**（`stock_move`）都能找到单据依据吗？（有 `ref_type`/`ref_no`，但单据是否存在？）
- **每个业务状态迁移**（`core_state_transition`）都能对上相应的库存影响吗？
  （例如"发运"应当有出库流水；"上架"应当有入库流水）

## 这里的难点：不能"一刀切"
状态迁移与库存影响**不是一一对应**的：
- 下达（1→2）会预占但不动物理库存；
- 取消可能只改状态（未拣货时）；
- 一张单可能有多次部分上架（多笔流水对一次迁移）。

所以本命令不做"数量必须相等"的断言，而是检查**方向性缺失**：
哪些迁移事件**应该**有流水却一条都没有。这是追责链真正会断的地方。

## 判定
| 检查 | 不通过意味着 |
|---|---|
| 流水引用的单据不存在 | 有孤立的库存变动，无法追溯到单据 |
| 上架事件无任何 putaway 流水 | 货动了但没记录，或状态推进了却没操作 |
| 发运事件无任何 dispatch 流水 | 出库没记账 |
| 迁序（seq）不连续 | 审计有缺口（漏记或删除） |

只读，不改数据。退出码 1 = 发现缺口。
"""

from __future__ import annotations

from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError

from asn.models import AsnListModel
from core.models import StateTransition
from dn.models import DnListModel
from inventory.models import StockMove

__all__ = []

# 这些事件理论上必然伴随物理库存变动
STOCK_MOVING_EVENTS = {
    ("asn", "putaway"): "putaway",
    ("dn", "ship"): "dispatch",
}
# 只改状态、不动物理库存的事件（不要求有流水）
NON_MOVING_EVENTS = {
    ("asn", "confirm"), ("asn", "arrive"), ("asn", "sort"),
    ("dn", "release"), ("dn", "start_pick"), ("dn", "confirm_pick"),
    ("dn", "close"), ("dn", "cancel"),                # cancel 在未拣货时不动库存
    ("asn", "cancel"),
}


class Command(BaseCommand):
    help = "审计与流水一致性检查（追责链是否闭合）"

    def add_arguments(self, parser):
        parser.add_argument("--tenant", required=True)
        parser.add_argument("--limit", type=int, default=10, help="每类问题最多列几条样例")

    def handle(self, *args, **options):
        tenant = options["tenant"]
        limit = options["limit"]
        problems: list[str] = []

        transitions = list(
            StateTransition.objects.filter(tenant_id=tenant).order_by("doc_type", "doc_no", "seq")
        )
        moves = list(StockMove.objects.filter(tenant_id=tenant))

        # ---------- 1) 流水引用的单据必须存在 ----------
        orphan = []
        for m in moves:
            if not m.ref_no:
                continue
            if m.ref_type in ("putaway", "bin_move"):
                if not AsnListModel.objects.filter(openid=tenant, asn_code=m.ref_no).exists():
                    orphan.append(m)
            elif m.ref_type == "dispatch":
                if not DnListModel.objects.filter(openid=tenant, dn_code=m.ref_no).exists():
                    orphan.append(m)
        if orphan:
            problems.append(f"{len(orphan)} 笔流水引用了不存在的单据")
            for m in orphan[:limit]:
                self.stdout.write(f"    - move#{m.pk} ref={m.ref_type}/{m.ref_no}")

        # ---------- 2) 应该动库存的事件必须有流水 ----------
        moves_by_ref = defaultdict(int)
        for m in moves:
            moves_by_ref[(m.ref_type, m.ref_no)] += 1

        missing_moves = []
        for t in transitions:
            key = (t.doc_type, t.event)
            if key in NON_MOVING_EVENTS:
                continue
            ref_type = STOCK_MOVING_EVENTS.get(key)
            if ref_type is None:
                continue
            if moves_by_ref.get((ref_type, t.doc_no), 0) == 0:
                missing_moves.append(t)
        if missing_moves:
            problems.append(f"{len(missing_moves)} 次'应当动库存'的状态迁移没有对应流水")
            for t in missing_moves[:limit]:
                self.stdout.write(
                    f"    - {t.doc_type}/{t.doc_no} 事件={t.event} "
                    f"{t.from_state}->{t.to_state}"
                )

        # ---------- 3) 审计序号连续 ----------
        by_doc = defaultdict(list)
        for t in transitions:
            by_doc[(t.doc_type, t.doc_no)].append(t.seq)
        gaps = []
        for doc, seqs in by_doc.items():
            seqs.sort()
            expect = list(range(1, len(seqs) + 1))
            if seqs != expect:
                gaps.append((doc, seqs))
        if gaps:
            problems.append(f"{len(gaps)} 张单据的审计序号不连续")
            for doc, seqs in gaps[:limit]:
                self.stdout.write(f"    - {doc[0]}/{doc[1]} seq={seqs}")

        # ---------- 4) 单据当前状态必须等于最后一条审计 ----------
        # 审计里存的是状态键（"allocated"），单据表存的是旧整数码（2）：
        # 两边必须能对上。认不出来的键**不能跳过**——那是状态机改过却没迁移数据的信号。
        from domain.documents import AsnState, DnState

        key_to_code = {
            "dn": {state.key: state.legacy_code for state in DnState},
            "asn": {state.key: state.legacy_code for state in AsnState},
        }
        last_by_doc = {}
        for t in transitions:                    # 已按 doc_type, doc_no, seq 排序
            last_by_doc[(t.doc_type, str(t.doc_no))] = t.to_state

        doc_specs = (
            ("dn", DnListModel, "dn_code", "dn_status"),
            ("asn", AsnListModel, "asn_code", "asn_status"),
        )
        drifted, unaudited, unknown = [], [], []
        for doc_type, model, code_field, status_field in doc_specs:
            for code, status in model.objects.filter(
                openid=tenant, is_delete=False
            ).values_list(code_field, status_field):
                key = (doc_type, str(code))
                current = int(status)
                if key not in last_by_doc:
                    # 初始状态（1=草稿/预订单）本来就没有迁移，不算绕过
                    if current != 1:
                        unaudited.append((key, current))
                    continue
                state_key = str(last_by_doc[key])
                mapped = key_to_code[doc_type].get(state_key)
                if mapped is None:
                    unknown.append((key, state_key))
                elif mapped != current:
                    drifted.append((key, state_key, mapped, current))

        if drifted:
            problems.append(f"{len(drifted)} 张单据的状态与最后一条审计不一致")
            for key, state_key, mapped, current in drifted[:limit]:
                self.stdout.write(
                    f"    - {key[0]}/{key[1]} 审计={state_key}({mapped}) 实际={current}"
                )
        if unaudited:
            problems.append(f"{len(unaudited)} 张单据改过状态但没有任何审计记录")
            for key, current in unaudited[:limit]:
                self.stdout.write(f"    - {key[0]}/{key[1]} 实际={current}（应为初始 1）")
        if unknown:
            problems.append(f"{len(unknown)} 张单据的审计状态键无法识别")
            for key, state_key in unknown[:limit]:
                self.stdout.write(f"    - {key[0]}/{key[1]} 审计={state_key}")

        # ---------- 汇总 ----------
        self.stdout.write("")
        self.stdout.write(
            f"审计 {len(transitions)} 条 / 流水 {len(moves)} 笔 / 涉及单据 {len(by_doc)} 张"
        )
        if problems:
            self.stdout.write(self.style.ERROR("TRACE_GAPS_FOUND"))
            for p in problems:
                self.stdout.write(f"  - {p}")
            raise CommandError("审计与流水存在缺口：" + "；".join(problems))

        self.stdout.write(self.style.SUCCESS("TRACE_CONSISTENT"))
