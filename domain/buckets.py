"""库位属性 → 库存状态 → 旧计数桶：唯一一份映射。

## 为什么需要单独一个模块

这条映射原来在三个地方各写了一份，而且**必须永远一致**：

| 位置 | 用途 |
|---|---|
| `asn/services/putaway.py` | 上架时决定写哪个在库桶 |
| `stock/services/bin_move.py` | 移库时决定从哪个桶搬到哪个桶 |
| `inventory/services/projection.py` | 对账时决定账本状态对应哪个桶 |

任何一处漂移，表现都是"某天对账突然多一条差异"，而且看任意单个模块都看不出问题。
放在 `domain/` 下：它只依赖状态枚举，不依赖任何 Django 模型，
所以三层都能引用，也不会造成循环导入。

## 映射的语义

| 库位属性 | 质量 | 锁定 | 旧计数桶 | 含义 |
|---|---|---|---|---|
| `Normal` | GOOD | FREE | `can_order_stock` | 可卖 |
| `Holding` | GOOD | HOLD | `hold_stock` | 质量没问题，但被冻结（客户已订/待判） |
| `Inspection` | QC | HOLD | `inspect_stock` | 待检，不能卖 |
| `Damage` | REJECT | HOLD | `damage_stock` | 破损，不能卖 |

未知属性按 "GOOD/HOLD" 处理（与旧系统一致）：宁可不可卖，也不要误卖。
"""

from __future__ import annotations

from domain.stock import BusinessState, QualityState

__all__ = [
    "BIN_PROPERTY_STATE",
    "STATE_TO_LEGACY_FIELD",
    "BIN_PROPERTY_TO_FIELD",
    "ONHAND_FIELDS",
    "state_of_bin_property",
    "field_of_state",
]

BIN_PROPERTY_STATE = {
    "Normal": (QualityState.GOOD, BusinessState.FREE),
    "Holding": (QualityState.GOOD, BusinessState.HOLD),
    "Inspection": (QualityState.QC, BusinessState.HOLD),
    "Damage": (QualityState.REJECT, BusinessState.HOLD),
}

STATE_TO_LEGACY_FIELD = {
    (QualityState.GOOD, BusinessState.FREE): "can_order_stock",
    (QualityState.GOOD, BusinessState.HOLD): "hold_stock",
    (QualityState.QC, BusinessState.HOLD): "inspect_stock",
    (QualityState.REJECT, BusinessState.HOLD): "damage_stock",
}

# 旧字段里属于"在库"的四个桶（onhand_stock = 四者之和）
ONHAND_FIELDS = ("can_order_stock", "hold_stock", "inspect_stock", "damage_stock")

BIN_PROPERTY_TO_FIELD = {
    prop: STATE_TO_LEGACY_FIELD[state] for prop, state in BIN_PROPERTY_STATE.items()
}

_FALLBACK_STATE = (QualityState.GOOD, BusinessState.HOLD)


def state_of_bin_property(bin_property: str | None):
    """库位属性 -> (质量, 锁定)。未知属性一律按"不可卖"处理。"""
    return BIN_PROPERTY_STATE.get(str(bin_property or ""), _FALLBACK_STATE)


def field_of_state(quality, business) -> str:
    """(质量, 锁定) -> 旧计数字段名。"""
    return STATE_TO_LEGACY_FIELD.get((quality, business), "hold_stock")
