"""把库位主数据与库存账本装配成上架候选集，再交给纯函数策略链决策。

三个刻意的处理：

1. **空位判断以账本为准，不信 `binset.empty_label`**。
   那个字段由旧代码维护，只要有一处漏改就会撒谎；账本上的数量才是事实。

2. **库位属性映射到「质量 × 锁定」**，而不是猜。
   Normal→合格可用；Inspection→待检且锁定；Holding→合格但冻结；Damage→不合格且冻结。
   未知属性一律按"冻结"处理：宁可少放，不可把可售货放进未知区域。

3. **容量为 NULL 表示"未知"，不是"零"**。
   未知就不据此拒绝，但在 Decision.reasons 里留痕，方便后续补主数据。
"""

from django.db.models import Q, Sum

from binset.models import ListModel as BinModel
from domain.putaway import BinCandidate, Decision, PutawayRequest, choose
from domain.stock import BusinessState, QualityState
from inventory.models import StockBalance

__all__ = ["bin_state", "suggest_putaway"]

# 库位属性 -> (质量状态, 锁定状态)
_BIN_STATE: dict[str, tuple[QualityState, BusinessState]] = {
    "Normal": (QualityState.GOOD, BusinessState.FREE),
    "Inspection": (QualityState.QC, BusinessState.HOLD),
    "Holding": (QualityState.GOOD, BusinessState.HOLD),
    "Damage": (QualityState.REJECT, BusinessState.HOLD),
}
_FALLBACK_STATE = (QualityState.GOOD, BusinessState.HOLD)


def bin_state(bin_property: str) -> tuple[QualityState, BusinessState]:
    """库位属性映射；未知属性按冻结处理（保守）。"""
    return _BIN_STATE.get(str(bin_property or ""), _FALLBACK_STATE)


def suggest_putaway(
    *,
    tenant_id: str,
    warehouse_id: int,
    sku_id: int,
    qty: int,
    quality: QualityState = QualityState.GOOD,
    business: BusinessState = BusinessState.FREE,
    zone_id: int | None = None,
    needs_cross_dock: bool = False,
) -> Decision:
    """推荐上架库位；返回 Decision（含命中步骤与跳过原因）。"""
    bins = list(
        BinModel.objects.filter(openid=tenant_id, is_delete=False)
        .only("id", "bin_name", "bin_property", "zone_id", "capacity",
              "is_pick_face", "is_staging", "distance_rank")
    )
    if not bins:
        return Decision(step=choose([], PutawayRequest(
            sku_id=sku_id, qty=qty, quality=quality, business=business,
            zone_id=zone_id, needs_cross_dock=needs_cross_dock)).step,
            bin_id=None, reasons=("没有可用库位记录",))

    bin_ids = [b.id for b in bins]
    rows = (
        StockBalance.objects.filter(
            tenant_id=tenant_id, warehouse_id=warehouse_id, bin_id__in=bin_ids
        )
        .values("bin_id")
        .annotate(
            total=Sum("qty"),
            same=Sum("qty", filter=Q(
                sku_id=sku_id,
                quality_state=quality.value,
                business_state=business.value,
            )),
        )
    )
    agg = {r["bin_id"]: (int(r["total"] or 0), int(r["same"] or 0)) for r in rows}

    candidates = []
    for b in bins:
        total, same = agg.get(b.id, (0, 0))
        quality_of_bin, business_of_bin = bin_state(b.bin_property)
        candidates.append(
            BinCandidate(
                bin_id=b.id,
                quality=quality_of_bin,
                business=business_of_bin,
                empty=total == 0,
                is_virtual=False,
                is_pick_face=b.is_pick_face,
                is_hold=b.bin_property == "Holding",
                is_staging=b.is_staging,
                zone_id=b.zone_id,
                capacity=b.capacity,
                current_qty=total,
                same_sku_qty=same,
                distance_rank=b.distance_rank,
            )
        )

    request = PutawayRequest(
        sku_id=sku_id, qty=qty, quality=quality, business=business,
        zone_id=zone_id, needs_cross_dock=needs_cross_dock,
    )
    return choose(candidates, request)
