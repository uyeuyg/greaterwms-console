"""差异基线比对：回答"今天这条差异，是新长出来的还是上周就有"。

## 为什么需要

清单 B6「判断这是新增差异还是历史遗留」原本只能人工，方法是"对照 A1 基线"。
但人对着两列数字回忆，结论往往是"好像上周也有"——而这个判断直接决定要不要回滚。

## 判据

把两次对账快照里的差异**按业务键**比对：

- **NEW**：今天有、基线没有 —— 需要立刻解释；
- **PERSISTENT**：两次都有 —— 历史遗留，按既有节奏处理；
- **RESOLVED**：基线有、今天没有 —— 已修好，可以确认收尾。

键的定义按层不同（见 `LAYER_KEYS`）：单头计数用 `(商品, 字段)`，库位明细用 `(库位, 商品)`。

## 边界

- 只比对快照里**实际记了明细的层**。老快照只存了层1/层2，
  此时后四层会明确标注"基线未记录该层"，而不是假装"没有差异"——
  把"没记"当成"没有"是最容易骗过自己的一种错。
"""

from __future__ import annotations

__all__ = ["LAYER_KEYS", "classify_delta", "compare_latest"]

# 每层的"同一个差异"怎么认定
LAYER_KEYS = {
    "stocklist": lambda d: (str(d.get("goods_code") or ""), str(d.get("field") or "")),
    "stockbin": lambda d: (str(d.get("bin_name") or ""), str(d.get("goods_code") or "")),
    "allocation": lambda d: (str(d.get("goods_code") or ""),),
    "backorder": lambda d: (str(d.get("goods_code") or ""),),
    "derived": lambda d: (str(d.get("goods_code") or ""), str(d.get("field") or "")),
    "commitment": lambda d: (str(d.get("goods_code") or ""), str(d.get("field") or "")),
}

LAYER_LABELS = {
    "stocklist": "单头计数",
    "stockbin": "库位明细",
    "allocation": "预占",
    "backorder": "欠货",
    "derived": "派生",
    "commitment": "承诺",
}


def _keys(layer: str, rows) -> set:
    key = LAYER_KEYS[layer]
    return {key(r) for r in (rows or [])}


def classify_delta(current: dict, baseline: dict) -> dict:
    """比较两份快照的差异明细。

    :param current: 本次快照 detail（{层: [差异...]}）
    :param baseline: 基线快照 detail
    :returns: {layers: {...}, new_total, persistent_total, resolved_total,
               missing_layers: [...]}
    """
    layers: dict[str, dict] = {}
    missing: list[str] = []
    new_total = persistent_total = resolved_total = 0

    for layer in LAYER_KEYS:
        if layer not in baseline:
            missing.append(layer)
            continue

        cur = _keys(layer, current.get(layer))
        base = _keys(layer, baseline.get(layer))

        new = sorted(cur - base)
        persistent = sorted(cur & base)
        resolved = sorted(base - cur)

        layers[layer] = {
            "label": LAYER_LABELS[layer],
            "new": new,
            "new_count": len(new),
            "persistent_count": len(persistent),
            "resolved_count": len(resolved),
            "resolved": resolved,
        }
        new_total += len(new)
        persistent_total += len(persistent)
        resolved_total += len(resolved)

    return {
        "layers": layers,
        "new_total": new_total,
        "persistent_total": persistent_total,
        "resolved_total": resolved_total,
        "missing_layers": [LAYER_LABELS[m] for m in missing],
    }


class NoBaseline(LookupError):
    """没有可用基线：要么一条快照都没有，要么窗口内只有一条。"""


def compare_latest(tenant_id: str, baseline_days: int = 7) -> dict:
    """取最近快照与窗口内最早快照，返回比对结果（含两个快照的时间与差异数）。

    :raises NoBaseline: 没有快照 / 窗口内没有更早的快照
    """
    from datetime import timedelta

    from django.utils import timezone

    from inventory.models import ReconcileRun

    runs = list(ReconcileRun.objects.filter(tenant_id=tenant_id).order_by("-ran_at")[:200])
    if not runs:
        raise NoBaseline("没有任何对账快照；先跑 reconcile_inventory --record")

    latest = runs[0]
    since = timezone.now() - timedelta(days=max(1, int(baseline_days)))
    candidates = [r for r in runs[1:] if r.ran_at >= since]
    if not candidates:
        raise NoBaseline(
            f"窗口 {baseline_days} 天内没有更早的快照可作基线；"
            "把 --baseline-days 放大，或先积累几天快照"
        )
    baseline = candidates[-1]

    result = classify_delta(latest.detail or {}, baseline.detail or {})
    result.update({
        "tenant": tenant_id,
        "latest_at": latest.ran_at.isoformat(),
        "baseline_at": baseline.ran_at.isoformat(),
        "latest_diff_count": latest.diff_count,
        "baseline_diff_count": baseline.diff_count,
    })
    return result
