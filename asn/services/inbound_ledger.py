"""入库路径的账本写入：建单 / 到货 / 开始分拣 / 分拣结算 / 取消。

## 为什么需要这个模块

切换前的旧入库流程只动旧计数桶（`asn_stock -> pre_load -> pre_sort -> sorted`），
**一行账本都不写**。实测（切换后第一次真实收货）：

```
建单 10 件 -> 到货 -> 分拣 -> 账本仍为空
层5 报差异：sorted_stock 期望 0 实际 10
尝试上架 -> PreconditionFailed: 库存不足：bin=__STAGE_SORTED__ 当前 0，需要 10
```

也就是说：影子期第一天就会红，且第一批真实收货根本没法上架。

## 每条写入对应哪个旧计数

| 旧动作 | 旧计数变化 | 账本转移 |
|---|---|---|
| 建单 | `goods_qty +q`、`asn_stock +q` | 外部 → `__STAGE_ASN__` |
| 取消/删除 | `goods_qty -q`、`asn_stock -q` | `__STAGE_ASN__` → 外部 |
| 到货 | `asn -q`、`pre_load +q` | `__STAGE_ASN__` → `__STAGE_PRE_LOAD__` |
| 开始分拣 | `pre_load -q`、`pre_sort +q` | `__STAGE_PRE_LOAD__` → `__STAGE_PRE_SORT__` |
| 分拣结算 | `pre_sort -期望`、`sorted +实收`、`goods_qty += 溢余-短缺` | `__STAGE_PRE_SORT__` → `__STAGE_SORTED__`（实收）；短缺部分 → 外部；溢余从外部 → `__STAGE_SORTED__` |
| 上架 | `sorted -q`、`onhand +q` | `__STAGE_SORTED__` → 真实库位（已有实现） |

状态一律用 `GOOD/FREE`，与期初结转写暂存位的口径一致——
否则上架时从 `GOOD/FREE` 扣不到货。
"""

from __future__ import annotations

from binset.models import ListModel as BinModel
from domain.errors import PreconditionFailed
from domain.stock import BusinessState, QualityState, StockRef, Transfer
from goods.models import ListModel as GoodsModel
from inventory.services.transfers import transfer
from warehouse.models import ListModel as WarehouseModel

__all__ = [
    "STAGE_ASN",
    "STAGE_PRE_LOAD",
    "STAGE_PRE_SORT",
    "record_order",
    "record_cancel",
    "record_arrive",
    "record_sort_start",
    "record_sort_settle",
]

STAGE_ASN = "__STAGE_ASN__"
STAGE_PRE_LOAD = "__STAGE_PRE_LOAD__"
STAGE_PRE_SORT = "__STAGE_PRE_SORT__"
STAGE_SORTED = "__STAGE_SORTED__"


def _stage_bin(tenant_id: str, name: str) -> BinModel:
    obj, _ = BinModel.objects.get_or_create(
        openid=tenant_id,
        bin_name=name,
        defaults=dict(
            bin_size="", bin_property="Normal", empty_label=False,
            creater="ledger", bar_code="", is_staging=True,
            is_pick_face=False, distance_rank=0, zone_id=None, capacity=None,
        ),
    )
    return obj


def _warehouse_id(tenant_id: str, warehouse_id: int | None) -> int:
    if warehouse_id:
        return int(warehouse_id)
    row = WarehouseModel.objects.filter(openid=tenant_id).order_by("id").first()
    if row is None:
        raise PreconditionFailed("仓库主数据不存在，无法记账")
    return int(row.id)


def _sku_id(tenant_id: str, goods_code: str) -> int:
    row = GoodsModel.objects.filter(
        openid=tenant_id, goods_code=str(goods_code), is_delete=False
    ).first()
    if row is None:
        raise PreconditionFailed(f"商品主数据不存在: {goods_code}")
    return int(row.id)


def _ref(warehouse_id: int, bin_id: int | None, sku_id: int) -> StockRef | None:
    if bin_id is None:
        return None
    return StockRef(
        warehouse_id=warehouse_id, bin_id=bin_id, sku_id=sku_id, batch_id=None,
        quality=QualityState.GOOD, business=BusinessState.FREE,
    )


def _move(
    *,
    tenant_id: str,
    warehouse_id: int,
    src_bin: str | None,
    dst_bin: str | None,
    goods_code: str,
    qty: int,
    event: str,
    doc_no: str,
    line_no: int,
    operator_id: str,
    ref_type: str = "asn",
) -> None:
    qty = int(qty)
    if qty <= 0:
        return
    wh = _warehouse_id(tenant_id, warehouse_id)
    sku = _sku_id(tenant_id, goods_code)
    src = _ref(wh, _stage_bin(tenant_id, src_bin).id, sku) if src_bin else None
    dst = _ref(wh, _stage_bin(tenant_id, dst_bin).id, sku) if dst_bin else None
    transfer(
        tenant_id=tenant_id,
        move=Transfer(src=src, dst=dst, qty=qty),
        ref_type=ref_type,
        ref_no=str(doc_no),
        ref_line_no=int(line_no),
        operator_id=operator_id or "system",
        # 键按"单据行 + 事件"稳定：重试/重放命中同一笔流水，不会重复入账
        idempotency_key=f"{ref_type}:{event}:{tenant_id}:{doc_no}:{line_no}",
    )


def record_order(*, tenant_id, goods_code, qty, doc_no, line_no,
                 operator_id="", warehouse_id=None) -> None:
    """建单：货在途（外部 -> __STAGE_ASN__）。"""
    _move(tenant_id=tenant_id, warehouse_id=warehouse_id, src_bin=None,
          dst_bin=STAGE_ASN, goods_code=goods_code, qty=qty, event="order",
          doc_no=doc_no, line_no=line_no, operator_id=operator_id)


def record_cancel(*, tenant_id, goods_code, qty, doc_no, line_no,
                  operator_id="", warehouse_id=None) -> None:
    """取消/删除：在途货退回外部（__STAGE_ASN__ -> 外部）。"""
    _move(tenant_id=tenant_id, warehouse_id=warehouse_id, src_bin=STAGE_ASN,
          dst_bin=None, goods_code=goods_code, qty=qty, event="cancel",
          doc_no=doc_no, line_no=line_no, operator_id=operator_id)


def record_arrive(*, tenant_id, goods_code, qty, doc_no, line_no,
                  operator_id="", warehouse_id=None) -> None:
    """到货：在途 -> 待卸（__STAGE_ASN__ -> __STAGE_PRE_LOAD__）。"""
    _move(tenant_id=tenant_id, warehouse_id=warehouse_id, src_bin=STAGE_ASN,
          dst_bin=STAGE_PRE_LOAD, goods_code=goods_code, qty=qty, event="arrive",
          doc_no=doc_no, line_no=line_no, operator_id=operator_id)


def record_sort_start(*, tenant_id, goods_code, qty, doc_no, line_no,
                      operator_id="", warehouse_id=None) -> None:
    """开始分拣：待卸 -> 待分拣（__STAGE_PRE_LOAD__ -> __STAGE_PRE_SORT__）。"""
    _move(tenant_id=tenant_id, warehouse_id=warehouse_id, src_bin=STAGE_PRE_LOAD,
          dst_bin=STAGE_PRE_SORT, goods_code=goods_code, qty=qty, event="sort_start",
          doc_no=doc_no, line_no=line_no, operator_id=operator_id)


def record_sort_settle(*, tenant_id, goods_code, expected, actual, doc_no, line_no,
                       operator_id="", warehouse_id=None) -> None:
    """分拣结算：待分拣 -> 已分拣（实收）；短缺退回外部；溢余从外部入库。

    三种情况都要处理，否则账本会与旧计数分叉：
    - 实收 < 期望：差额是"短收"，从 __STAGE_PRE_SORT__ 退回外部；
    - 实收 = 期望：只做一次转移；
    - 实收 > 期望：多出来的部分从外部进 __STAGE_SORTED__。
    """
    expected, actual = int(expected), int(actual)
    moved = min(expected, actual)

    _move(tenant_id=tenant_id, warehouse_id=warehouse_id, src_bin=STAGE_PRE_SORT,
          dst_bin=STAGE_SORTED, goods_code=goods_code, qty=moved, event="sort",
          doc_no=doc_no, line_no=line_no, operator_id=operator_id)

    if actual < expected:
        _move(tenant_id=tenant_id, warehouse_id=warehouse_id, src_bin=STAGE_PRE_SORT,
              dst_bin=None, goods_code=goods_code, qty=expected - actual,
              event="sort_short", doc_no=doc_no, line_no=line_no,
              operator_id=operator_id)

    if actual > expected:
        _move(tenant_id=tenant_id, warehouse_id=warehouse_id, src_bin=None,
              dst_bin=STAGE_SORTED, goods_code=goods_code, qty=actual - expected,
              event="sort_over", doc_no=doc_no, line_no=line_no,
              operator_id=operator_id)
