"""库存转移的唯一写入口。

调用方负责业务语义（哪个单据、什么原因），这里保证三件事：
1. **幂等**：同一 idempotency_key 只产生一笔流水，重复调用不重复扣减；
2. **不留负库存**：出方用条件更新，扣不动就整笔失败（不是扣成负数再校正）；
3. **流水与余额同源**：先占位流水，再动余额，失败整体回滚，不存在"动了账没记流水"。
"""

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from domain.errors import PreconditionFailed
from domain.stock import StockRef, Transfer
from inventory.models import StockBalance, StockMove

__all__ = ["transfer", "available_qty"]


NO_BATCH = 0  # 哨兵值：表示"无批次"


def _key(tenant_id: str, ref: StockRef) -> dict:
    """库存位置的唯一定位键。

    **`batch_id` 必须落成哨兵 0，不能留 NULL。**
    原因：PG 认为 NULL 互不相等，`UNIQUE(... , batch_id, ...)` 在 batch_id 为 NULL 时
    形同虚设。实测最小实验：同一键连插 3 次全部成功，表里出现 3 行。
    放到业务上就是——并发入库到同一个空库位、且商品没有批次时，
    会建出多条同键的库存行，而 `available_qty()` 只取第一行，
    于是"账上有 4 行各 10 件、系统认为只有 10 件"。

    这不是本轮改动引入的，是原本就存在的；只是按行 id 排序后并发写入变多，
    它才以"总量 100 → 70"、"目标库位 4 行各 10 件"的形式暴露出来。
    """
    return {
        "tenant_id": tenant_id,
        "warehouse_id": ref.warehouse_id,
        "bin_id": ref.bin_id,
        "sku_id": ref.sku_id,
        "batch_id": ref.batch_id if ref.batch_id is not None else NO_BATCH,
        "quality_state": ref.quality.value,
        "business_state": ref.business.value,
    }


def _increment(tenant_id: str, ref: StockRef, qty: int) -> None:
    """增加库存，行不存在则创建。

    顺序很讲究：**先尝试更新，失败才建行**。
    反过来（先查再建）在并发下必然重复建行——两个事务都查到"没有"，就都去建。

    建行撞唯一约束时不能假定"别人已经加过了"就跳过：
    对方可能刚建完还没提交、也可能建完就被回滚。所以重试是**再做一次加法**，
    而不是"认为已加上"。多次失败则抛出，让上层整笔回滚——
    宁可这次移库失败让人重试，也不能少加一件货。
    """
    key = _key(tenant_id, ref)
    now = timezone.now()

    for attempt in range(3):
        updated = StockBalance.objects.filter(**key).update(
            qty=F("qty") + qty, version=F("version") + 1, updated_at=now
        )
        if updated:
            return
        try:
            with transaction.atomic():  # savepoint：撞约束只回滚这一步
                StockBalance.objects.create(**key, qty=qty, version=1)
            return
        except IntegrityError:
            # 并发下别人刚建了同一行；回到循环顶部重做加法
            continue

    raise PreconditionFailed(
        f"库存写入冲突重试失败：bin={ref.bin_id} sku={ref.sku_id}，请重试本次操作"
    )


def _decrement(tenant_id: str, ref: StockRef, qty: int) -> None:
    key = _key(tenant_id, ref)
    updated = (
        StockBalance.objects.filter(**key)
        .filter(qty__gte=qty)
        .update(qty=F("qty") - qty, version=F("version") + 1, updated_at=timezone.now())
    )
    if updated != 1:
        current = StockBalance.objects.filter(**key).values_list("qty", flat=True).first()
        raise PreconditionFailed(
            f"库存不足：bin={ref.bin_id} sku={ref.sku_id} "
            f"{ref.quality.value}/{ref.business.value} 当前 {current or 0}，需要 {qty}"
        )


def _apply_ordered(tenant_id: str, move: Transfer) -> None:
    """双边转移：按 StockBalance 行 id 升序依次扣减/增加，消除 AB-BA 死锁。

    为什么必须先"确定两侧的行 id"再动手：
    死锁的成因是**加锁顺序不一致**。如果只是把两次 update 换个先后写，
    A→B 与 B→A 仍然顺序相反，问题照旧。必须让所有事务遵循同一个**可比较的键**。

    行可能不存在（首次入库到空库位），此时 `_increment` 会建行。
    建行没有"顺序"可言，但它会插入新行、不与既有行产生交叉等待，
    所以把"不存在的行"统一排在最前面即可（用 0 占位），顺序仍然全局一致。

    对 `_decrement` 而言顺序不影响结果：它带 `qty__gte` 条件，扣不动会抛错。
    之所以还按序，是为了让"扣减"与"增加"在同一条全局顺序线上，
    否则 B→A 的扣减会插到 A→B 的增加之前，又回到两种顺序。
    """
    src_id = _row_id(tenant_id, move.src)
    dst_id = _row_id(tenant_id, move.dst)

    # 0 表示该行尚不存在（稍后由 _increment 创建），排最前以保证确定性
    src_key = src_id or 0
    dst_key = dst_id or 0

    steps = [
        (src_key, "src", move.src),
        (dst_key, "dst", move.dst),
    ]
    # 稳定排序：id 相同时按原侧别（src 在前），避免同一对象被排成交替顺序
    steps.sort(key=lambda item: (item[0], 0 if item[1] == "src" else 1))

    for _, side, ref in steps:
        if side == "src":
            _decrement(tenant_id, ref, move.qty_int)
        else:
            _increment(tenant_id, ref, move.qty_int)


def _row_id(tenant_id: str, ref: StockRef) -> int | None:
    """取该库存位置的行 id；不存在返回 None。"""
    return (
        StockBalance.objects.filter(**_key(tenant_id, ref))
        .values_list("id", flat=True)
        .first()
    )


def transfer(
    *,
    tenant_id: str,
    move: Transfer,
    ref_type: str,
    ref_no: str,
    operator_id: str,
    idempotency_key: str,
    ref_line_no: int = 0,
    reason_code: str | None = None,
) -> StockMove:
    """执行一次库存转移并返回流水记录（重复调用返回已有流水，不重复执行）。"""
    if not ref_type or not ref_no:
        raise ValueError("ref_type / ref_no 必填")
    if not operator_id:
        raise ValueError("operator_id 必填（流水必须可追责）")
    if not idempotency_key:
        raise ValueError("idempotency_key 必填（幂等靠它，不靠调用方自觉）")

    with transaction.atomic():
        anchor = move.anchor
        try:
            with transaction.atomic():  # savepoint：唯一约束冲突时只回滚这一步
                record = StockMove.objects.create(
                    tenant_id=tenant_id,
                    warehouse_id=anchor.warehouse_id,
                    sku_id=anchor.sku_id,
                    batch_id=anchor.batch_id,
                    from_bin_id=move.src.bin_id if move.src else None,
                    from_quality=move.src.quality.value if move.src else None,
                    from_business=move.src.business.value if move.src else None,
                    to_bin_id=move.dst.bin_id if move.dst else None,
                    to_quality=move.dst.quality.value if move.dst else None,
                    to_business=move.dst.business.value if move.dst else None,
                    qty=move.qty_int,
                    ref_type=ref_type,
                    ref_no=ref_no,
                    ref_line_no=ref_line_no,
                    idempotency_key=idempotency_key,
                    operator_id=operator_id,
                    reason_code=reason_code,
                )
        except IntegrityError:
            # 只有"幂等键重复"才回查既有流水；其它完整性错误必须原样抛出，
            # 否则会被伪装成 DoesNotExist，掩盖真正的约束冲突。
            existing = StockMove.objects.filter(
                tenant_id=tenant_id, idempotency_key=idempotency_key
            ).first()
            if existing is None:
                raise
            # 标记"这是重放"：调用方据此**跳过旧表更新**。
            # 不加这个标记时，重放请求虽不动账本，却会照样扣旧库位行——
            # 实测 8 线程同键移库：账本 100->93，旧明细 100->44。
            existing.replayed = True
            return existing

        if move.src is not None and move.dst is not None:
            # 双向转移必须按固定顺序加锁，否则「A→B」与「B→A」并发时形成 AB-BA 死锁：
            #   线程1 先锁 A 等 B；线程2 先锁 B 等 A → 双方各持一把、各等对方，必死。
            # 实测（PG14，8 线程反向互移）：死锁被中止 7 次，5 轮结果完全一致。
            # 最小复现只需 2 个线程——不是概率问题，是结构缺陷。
            #
            # 解法：两次写操作都按 StockBalance 行 id 升序执行。
            # 所有事务看到同一个顺序，就不可能出现"我等你、你等我"的环。
            # 注意不能用 bin_id 排序：id 才是唯一且稳定可比较的（bin_id 可能为 NULL，
            # 且同一 bin 的多租户行 id 才唯一）。
            _apply_ordered(tenant_id, move)

            from_balance = available_qty(tenant_id, move.src)
            to_balance = available_qty(tenant_id, move.dst)
            StockMove.objects.filter(pk=record.pk).update(
                from_balance_after=from_balance, to_balance_after=to_balance
            )
            record.refresh_from_db()
            return record

        if move.src is not None:
            _decrement(tenant_id, move.src, move.qty_int)
        if move.dst is not None:
            _increment(tenant_id, move.dst, move.qty_int)

        from_balance = (
            available_qty(tenant_id, move.src) if move.src is not None else None
        )
        to_balance = (
            available_qty(tenant_id, move.dst) if move.dst is not None else None
        )
        # 结余回填：同一事务内完成，外部永远读不到半成品
        StockMove.objects.filter(pk=record.pk).update(
            from_balance_after=from_balance, to_balance_after=to_balance
        )
        record.refresh_from_db()

    return record


def available_qty(tenant_id: str, ref: StockRef) -> int:
    """某个位置的当前数量（不含推导，直接读投影）。"""
    return (
        StockBalance.objects.filter(**_key(tenant_id, ref))
        .values_list("qty", flat=True)
        .first()
        or 0
    )
