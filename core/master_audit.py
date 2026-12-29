"""主数据变更留痕的最小实现：只在**有变化时**写一行，粒度到字段。

## 为什么不用"整行 before/after 存一份 JSON"
- 查询"这个库位什么时候被改成 Zone 3"时，JSON 要逐条解析，没法建索引；
- 而且整行快照会把无关字段（`update_time` 之类）也卷进来，噪音大。

## 为什么显式调用而不是信号
`post_save` 信号拿不到"旧值"，而这里最关键的恰恰是**旧值**；
硬要在信号里再查一次库，会引入额外查询且并发下不可靠（读到的可能已是新值）。

## 局限（如实记录）
只覆盖经过视图的修改。直接跑 ORM / 人工改库仍留不下痕迹——
那属于数据库权限管理范畴，不是应用层能兜住的。
"""

from __future__ import annotations

from core.models import MasterDataChange

# 影响上架决策或现场信息的字段：只对这些留痕，避免噪音
TRACKED_FIELDS = (
    "bin_name", "bin_property", "bin_size",
    "zone_id", "capacity", "is_staging", "empty_label",
)


def snapshot(instance, fields=TRACKED_FIELDS) -> dict:
    return {f: getattr(instance, f, None) for f in fields}


def record_changes(*, tenant_id: str, entity: str, entity_key: str,
                   before: dict, after: dict, operator_id: str) -> int:
    """对比前后快照，把有变化的字段写进变更表。返回写入行数。"""
    rows = []
    for field in TRACKED_FIELDS:
        if field not in before and field not in after:
            continue
        old, new = before.get(field), after.get(field)
        if old == new:
            continue
        rows.append(MasterDataChange(
            tenant_id=str(tenant_id), entity=entity, entity_key=str(entity_key),
            field=field,
            old_value=None if old is None else str(old),
            new_value=None if new is None else str(new),
            operator_id=str(operator_id),
        ))
    if rows:
        MasterDataChange.objects.bulk_create(rows)
    return len(rows)
