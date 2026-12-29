"""预占服务：建立、释放、以及"可用量推导"。

设计依据（见 memory/records/domain/stock-status-allocation-putaway.md）：
- 预占是承诺，不是实物位移，因此不写库存余额，只写 `stock_allocation`；
- 可用量 = 合格可用余额（非暂存库位） - 活跃预占；
- 预占必须能释放（取消、改期、短拣），否则会造成"锁死"。

本模块只做预占这一层；出库扣减仍走 `transfer()`，两者在同一事务里组合。
"""

from binset.models import ListModel as BinModel
from django.db import IntegrityError, transaction
from django.db.models import Sum

from domain.errors import PreconditionFailed
from inventory.models import (
    ACTIVE_ALLOCATION_STATES,
    BLOCKING_ALLOCATION_STATES,
    AllocationState,
    StockAllocation,
    StockBalance,
    StockLock,
)

__all__ = [
    "ACTIVE_ALLOCATION_STATES",
    "BLOCKING_ALLOCATION_STATES",
    "lock_sku",
    "allocated_qty",
    "available_for",
    "release",
    "reserve",
]


def _physical_available(tenant_id: str, sku_id: int) -> int:
    """合格可用、且不在暂存/越库库位的在库量。"""
    staging = set(
        BinModel.objects.filter(openid=tenant_id, is_staging=True).values_list("id", flat=True)
    )
    total = 0
    rows = StockBalance.objects.filter(
        tenant_id=tenant_id, sku_id=sku_id, quality_state="GOOD", business_state="FREE",
    ).values("bin_id", "qty")
    for row in rows:
        if row["bin_id"] in staging:
            continue
        total += int(row["qty"])
    return total


def allocated_qty(tenant_id: str, sku_id: int) -> int:
    """占用可用量的预占量（open/allocated）。

    不含 `picked`：货已进已拣暂存，不再属于可用区。
    """
    return int(
        StockAllocation.objects.filter(
            tenant_id=tenant_id, sku_id=sku_id, state__in=BLOCKING_ALLOCATION_STATES,
        ).aggregate(total=Sum("qty"))["total"]
        or 0
    )


def available_for(tenant_id: str, sku_id: int) -> int:
    """可承诺量：在库可用 - 已预占。可为 0，不会为负（负值说明数据已坏）。"""
    return _physical_available(tenant_id, sku_id) - allocated_qty(tenant_id, sku_id)


def lock_sku(tenant_id: str, sku_id: int) -> None:
    """锁住 (租户, SKU) 的预占锁行，必须在外层事务里调用。

    没有可用库存余额行时也能锁（锁行恒存在），这是它比"锁余额行"更可靠的地方。
    """
    StockLock.objects.get_or_create(tenant_id=tenant_id, sku_id=sku_id)
    # get_or_create 之后再取一次并加锁：保证拿到的是已提交的那一行
    StockLock.objects.select_for_update().get(tenant_id=tenant_id, sku_id=sku_id)


def reserve(
    *,
    tenant_id: str,
    doc_type: str,
    doc_no: str,
    lines: list[dict],
    warehouse_id: int | None = None,
) -> list[StockAllocation]:
    """按单据行预占库存。

    :param lines: [{"line_no": int, "sku_id": int, "qty": int}, ...]
    :raises PreconditionFailed: 可用量不足 / 同一单据行重复预占 / 数量非法
    """
    if not doc_no:
        raise ValueError("doc_no 必填")
    if not lines:
        raise ValueError("没有可预占的明细行")

    created: list[StockAllocation] = []
    with transaction.atomic():
        for line in lines:
            try:
                line_no = int(line.get("line_no"))
                sku_id = int(line.get("sku_id"))
                qty = int(line.get("qty"))
            except (TypeError, ValueError):
                raise PreconditionFailed(f"预占行格式错误: {line!r}") from None
            if qty <= 0:
                raise PreconditionFailed("预占数量必须大于 0")

            # 先锁后算：两个并发请求会在这里排队，"读-判-写"因此变成串行
            lock_sku(tenant_id, sku_id)
            avail = available_for(tenant_id, sku_id)
            if qty > avail:
                raise PreconditionFailed(
                    f"可用库存不足: sku {sku_id} 可用 {avail}，本次需要 {qty}"
                )

            try:
                with transaction.atomic():
                    created.append(
                        StockAllocation.objects.create(
                            tenant_id=tenant_id,
                            warehouse_id=warehouse_id,
                            doc_type=doc_type,
                            doc_no=doc_no,
                            line_no=line_no,
                            sku_id=sku_id,
                            qty=qty,
                            state=AllocationState.ALLOCATED.value,
                        )
                    )
            except IntegrityError:
                raise PreconditionFailed(
                    f"该单据行已预占: {doc_type}:{doc_no}#{line_no}"
                ) from None

    return created


def release(*, tenant_id: str, doc_type: str, doc_no: str, reason: str) -> int:
    """释放该单据所有活跃预占，返回释放行数。

    释放是"撤销承诺"，不是"退货"：库存余额不动，只是可用量恢复。
    """
    updated = StockAllocation.objects.filter(
        tenant_id=tenant_id, doc_type=doc_type, doc_no=doc_no,
        state__in=ACTIVE_ALLOCATION_STATES,
    ).update(state=AllocationState.RELEASED.value, release_reason=reason[:64] if reason else None)
    return updated
