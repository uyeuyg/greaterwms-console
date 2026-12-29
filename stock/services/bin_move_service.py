"""库内移库：把货从一个库位搬到同仓另一个库位。

语义（逆向自 `stock/views.py::StockBinViewSet.update`，并已在 02 文档记录）：

    可移动量 = stockbin.goods_qty - stockbin.pick_qty
    移库不改变总在库，只改变分布与桶

因此本服务三段式：账本（桶/库位转移）→ 旧库位明细（减源增目标）→ 旧计数（属性桶变化）。

与旧实现的差异：

| 项 | 旧实现 | 本实现 |
|---|---|---|
| 可移量判断 | `goods_qty - pick_qty - qty > 0`（**相等即失败**） | `>= qty` 允许恰好移完 |
| 目标库位明细 | **总是新建一行** | 同库位同商品同属性则合并 |
| 归零行 | 移完删除全库三项归零行 | 归零保留 |
| 事务 | 无 | 调用方应包事务（本服务内不加，便于组合） |
"""

from django.db import transaction
from django.db.models import Q

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from stock.models import StockBinModel as StockBin
from stock.services.bin_move import plan_bucket_move
from stock.services.counters import adjust_counters

from domain.errors import PreconditionFailed
from domain.stock import StockRef, Transfer
from inventory.services.putaway import bin_state
from inventory.services.transfers import available_qty, transfer

__all__ = ["move_bin_stock"]


def move_bin_stock(*args, **kwargs):
    """对外入口：**自带事务**。

    调用方不必再包 `transaction.atomic()`（包了就是嵌套 savepoint，无害）。
    这样无论从视图、命令还是脚本调用，中途异常都不会留下半截数据。
    """
    with transaction.atomic():
        return _move_bin_stock(*args, **kwargs)

def _move_bin_stock(
    *,
    tenant_id: str,
    warehouse_id: int,
    goods_code: str,
    from_bin: str,
    to_bin: str,
    qty: int,
    operator_id: str,
    idempotency_key: str,
) -> dict:
    """库内移库；返回各层变化，便于调用方记录。

    :param idempotency_key: 必填。移库会被重复提交（双击、重试），幂等键由调用方给
        （如前端一次操作生成一个 token）；服务不自动生成，因为自动生成等于没有幂等。
    """
    qty = int(qty)
    if qty <= 0:
        raise PreconditionFailed("移库数量必须为正")
    if str(from_bin) == str(to_bin):
        raise PreconditionFailed("源库位与目标库位相同")

    src_bin = BinModel.objects.filter(openid=tenant_id, bin_name=str(from_bin), is_delete=False).first()
    dst_bin = BinModel.objects.filter(openid=tenant_id, bin_name=str(to_bin), is_delete=False).first()
    if src_bin is None or dst_bin is None:
        raise PreconditionFailed(f"库位不存在: {from_bin if src_bin is None else to_bin}")
    if getattr(dst_bin, "is_staging", False):
        raise PreconditionFailed(f"目标库位是系统暂存位，不能作为移库终点: {to_bin}")

    goods = GoodsModel.objects.filter(
        openid=tenant_id, goods_code=str(goods_code), is_delete=False
    ).first()
    if goods is None:
        raise PreconditionFailed(f"商品主数据不存在: {goods_code}")

    # 加锁顺序必须全局一致，否则「A→B」与「B→A」并发会 AB-BA 死锁。
    # 实测（PG14）：修复前 8 线程反向互移，死锁被中止 7 次，5 轮完全一致，
    # 最小复现只要 2 个线程 —— 是结构缺陷，不是概率问题。
    #
    # 做法：**一次**把两个库位的相关行按 (库位名, id) 排序后全部锁住，
    # 再从这里取源行与目标行。这样不同事务拿锁顺序完全相同，不可能成环。
    # 不能只把"先锁源再锁目标"换成"先锁目标再锁源"——那只是把死锁方向反过来。
    locked_rows = list(
        StockBin.objects.select_for_update()
        .filter(openid=tenant_id, goods_code=str(goods_code))
        .filter(Q(bin_name=str(from_bin)) | Q(bin_name=str(to_bin)))
        .order_by("bin_name", "id")
    )

    # 旧库里同一(库位,商品)可能有多行（旧代码每次移库都新建一行），
    # 因此必须取全部行：可移量按合计判断，扣减按 id 顺序逐行消化。
    src_rows = [r for r in locked_rows if r.bin_name == str(from_bin)]
    if not src_rows:
        raise PreconditionFailed(f"源库位没有该商品: {from_bin}/{goods_code}")

    # 可移动量 = Σ(在库 - 已被拣货任务占用)
    movable = sum(
        max(0, int(r.goods_qty) - int(r.pick_qty)) for r in src_rows
    )
    if movable < qty:
        total_qty = sum(int(r.goods_qty) for r in src_rows)
        total_pick = sum(int(r.pick_qty) for r in src_rows)
        raise PreconditionFailed(
            f"可移动量不足: {from_bin}/{goods_code} 在库 {total_qty}、"
            f"已预拣 {total_pick}，可移 {movable}，本次要移 {qty}"
        )

    src_property = str(src_bin.bin_property)
    dst_property = str(dst_bin.bin_property)
    move = plan_bucket_move(src_property, dst_property, qty)

    # 1) 账本：按库位属性映射到的质量/业务状态转移
    src_state = bin_state(src_property)
    dst_state = bin_state(dst_property)
    record = transfer(
        tenant_id=tenant_id,
        move=Transfer(
            src=StockRef(warehouse_id=warehouse_id, bin_id=src_bin.id, sku_id=goods.id,
                         batch_id=None, quality=src_state[0], business=src_state[1]),
            dst=StockRef(warehouse_id=warehouse_id, bin_id=dst_bin.id, sku_id=goods.id,
                         batch_id=None, quality=dst_state[0], business=dst_state[1]),
            qty=qty,
        ),
        ref_type="bin_move",
        ref_no=f"{from_bin}->{to_bin}",
        ref_line_no=0,
        operator_id=operator_id,
        idempotency_key=idempotency_key,
    )

    if getattr(record, "replayed", False):
        # 幂等重放：账本与旧表都已在首次请求里改过，这里绝不能再动。
        return {
            "idempotent_replay": True,
            "from_bin": str(from_bin),
            "to_bin": str(to_bin),
            "goods_code": str(goods_code),
            "qty": int(qty),
            "move_id": record.pk,
        }

    # 2) 旧库位明细：源减（跨行消化）；目标同(库位,商品,属性)则合并，否则新建
    remaining = qty
    for row in src_rows:
        if remaining <= 0:
            break
        take = min(remaining, max(0, int(row.goods_qty) - int(row.pick_qty)))
        if take <= 0:
            continue
        row.goods_qty = int(row.goods_qty) - take
        row.save(update_fields=["goods_qty", "update_time"])
        remaining -= take
    if remaining > 0:
        raise PreconditionFailed(f"源库位在库量异常: {from_bin}/{goods_code}")

    src_row = src_rows[0]      # 供后续取 t_code / create_time 等展示属性

    # 目标行从上面已锁定的集合里取，不再单独加锁（二次加锁会重新引入顺序问题）
    dst_row = next(
        (
            r
            for r in locked_rows
            if r.bin_name == str(to_bin) and r.bin_property == dst_property
        ),
        None,
    )
    if dst_row is None:
        dst_row = StockBin.objects.create(
            openid=tenant_id, bin_name=str(to_bin), goods_code=str(goods_code),
            goods_desc=goods.goods_desc, goods_qty=qty, bin_size=dst_bin.bin_size,
            bin_property=dst_property, t_code=src_row.t_code,
            create_time=src_row.create_time,
        )
    else:
        dst_row.goods_qty = int(dst_row.goods_qty) + qty
        dst_row.save(update_fields=["goods_qty", "update_time"])

    if bool(dst_bin.empty_label):
        BinModel.objects.filter(pk=dst_bin.pk).update(empty_label=False)

    # 源库位搬空则置空：判定用"是否还有数量"，不能用"是否还有行"——
    # 我们保留零行，按行判断会永远为真，等于这段逻辑失效。
    still_has_stock = (
        StockBin.objects.filter(
            openid=tenant_id, bin_name=str(from_bin)
        )
        .filter(Q(goods_qty__gt=0) | Q(pick_qty__gt=0) | Q(picked_qty__gt=0))
        .exists()
    )
    if not still_has_stock and not bool(src_bin.empty_label):
        BinModel.objects.filter(pk=src_bin.pk).update(empty_label=True)

    # 3) 旧计数：属性桶变化（同属性为空，不会重复扣）
    if move.deltas:
        adjust_counters(
            tenant_id=tenant_id, goods_code=str(goods_code),
            goods_desc=goods.goods_desc, **move.deltas,
        )

    return {
        "goods_code": str(goods_code),
        "from_bin": str(from_bin),
        "to_bin": str(to_bin),
        "qty": qty,
        "bucket_deltas": move.deltas,
        "source_remaining": int(src_row.goods_qty),
        "target_qty": int(dst_row.goods_qty),
        "ledger_target_after": available_qty(
            tenant_id,
            StockRef(warehouse_id=warehouse_id, bin_id=dst_bin.id, sku_id=goods.id,
                     batch_id=None, quality=dst_state[0], business=dst_state[1]),
        ),
    }
