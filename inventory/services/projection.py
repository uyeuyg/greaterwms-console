"""账本 → 旧字段的投影与对账（只读，不写库）。

为什么先做这一层：旧前端读的是 `stocklist` 的 15 个计数桶，新账本是
(库位, 质量, 锁定) 维度的余额。切换写入之前，必须先能**从账本算出旧字段应有的值**，
并且能逐 SKU 比出差异。否则一旦开始双写，两边不一致时没人说得清谁对。

本模块只做计算与比对：
- `ledger_buckets()`：账本按旧桶口径汇总（只统计物理库位，暂存/越库位不计入在库）
- `reconcile()`：账本值 vs 旧字段值，输出差异清单，不修改任何数据
"""

from dataclasses import dataclass

from binset.models import ListModel as BinModel
from django.db.models import Sum
from goods.models import ListModel as GoodsModel
from inventory.models import StockBalance

__all__ = ["AllocationDiff", "BinDiff", "BucketDiff", "DerivedDiff", "ledger_buckets",
           "reconcile", "reconcile_allocation", "reconcile_commitments",
           "reconcile_derived", "reconcile_stockbin"]

# (质量, 锁定) -> 旧字段名（与上架/移库共用一份，见 domain/buckets.py）
from domain.buckets import STATE_TO_LEGACY_FIELD as _STATE_TO_FIELD

# 旧字段里属于"在库"的四个桶（onhand = 四者之和）
from domain.buckets import ONHAND_FIELDS


@dataclass(frozen=True)
class BucketDiff:
    goods_code: str
    field: str
    ledger_qty: int
    legacy_qty: int

    @property
    def delta(self) -> int:
        return self.ledger_qty - self.legacy_qty


def ledger_buckets(tenant_id: str) -> tuple[dict[str, dict[str, int]], list[int]]:
    """按旧字段口径汇总账本。

    :returns: ({goods_code: {field: qty}}, 无法映射到商品的 sku_id 列表)
    只统计**非暂存**库位：越库/暂存区的货尚未上架，不应计入在库可用。
    """
    staging_bins = set(
        BinModel.objects.filter(openid=tenant_id, is_staging=True)
        .values_list("id", flat=True)
    )
    code_by_sku = dict(
        GoodsModel.objects.filter(openid=tenant_id)
        .values_list("id", "goods_code")
    )

    result: dict[str, dict[str, int]] = {}
    unmapped: list[int] = []

    # 逐行取值而不是数据库聚合：单租户库存行数量有限，先保证口径清晰可读；
    # 后续若成为瓶颈，可改为 GROUP BY 聚合（口径不变）。
    for row in StockBalance.objects.filter(tenant_id=tenant_id).values(
        "sku_id", "bin_id", "quality_state", "business_state", "qty"
    ):
        if row["bin_id"] in staging_bins:
            continue
        field = _STATE_TO_FIELD.get((row["quality_state"], row["business_state"]))
        if field is None:
            continue
        code = code_by_sku.get(row["sku_id"])
        if code is None:
            if row["sku_id"] not in unmapped:
                unmapped.append(row["sku_id"])
            continue
        bucket = result.setdefault(code, {f: 0 for f in ONHAND_FIELDS})
        bucket[field] += int(row["qty"])

    return result, unmapped


def reconcile(tenant_id: str, stocklist_model) -> list[BucketDiff]:
    """账本 vs 旧 `stocklist` 字段，逐 SKU 逐字段比差异。

    :param stocklist_model: 旧模型类（避免本模块 import stock，保持依赖单向）
    :returns: 差异清单；空列表表示完全一致
    """
    ledger, _unmapped = ledger_buckets(tenant_id)
    diffs: list[BucketDiff] = []

    # 旧 `can_order_stock` 语义是"可下单量"，已扣掉未拣的预占；
    # 账本余额是实物量。比较前要把预占扣掉，否则每一张在途出库单都会报差异。
    blocking = _blocking_by_goods(tenant_id)

    legacy_rows = stocklist_model.objects.filter(openid=tenant_id).values(
        "goods_code", *ONHAND_FIELDS
    )
    seen: set[str] = set()
    for row in legacy_rows:
        code = row["goods_code"]
        seen.add(code)
        expected = ledger.get(code, {f: 0 for f in ONHAND_FIELDS})
        for field in ONHAND_FIELDS:
            legacy_qty = int(row.get(field) or 0)
            ledger_qty = int(expected.get(field, 0))
            if field == "can_order_stock":
                ledger_qty -= blocking.get(code, 0)
            if legacy_qty != ledger_qty:
                diffs.append(BucketDiff(code, field, ledger_qty, legacy_qty))

    # 账本有、旧表没有的商品：说明账本里存在旧表未登记的库存
    for code, bucket in ledger.items():
        if code in seen:
            continue
        for field in ONHAND_FIELDS:
            qty = int(bucket.get(field, 0))
            if field == "can_order_stock":
                qty -= blocking.get(code, 0)
            if qty:
                diffs.append(BucketDiff(code, field, qty, 0))

    return diffs


def _blocking_by_goods(tenant_id: str) -> dict[str, int]:
    """未拣出的预占，按商品编码汇总（与旧 can_order 的口径对齐）。"""
    from django.db.models import Sum

    from inventory.models import BLOCKING_ALLOCATION_STATES, StockAllocation

    sku_to_code = dict(
        GoodsModel.objects.filter(openid=tenant_id).values_list("id", "goods_code")
    )
    result: dict[str, int] = {}
    for row in (
        StockAllocation.objects.filter(
            tenant_id=tenant_id, state__in=BLOCKING_ALLOCATION_STATES
        ).values("sku_id").annotate(total=Sum("qty"))
    ):
        code = sku_to_code.get(row["sku_id"])
        if code:
            result[code] = result.get(code, 0) + int(row["total"] or 0)
    return result


@dataclass(frozen=True)
class BinDiff:
    """库位级差异：账本某库位某商品的总量 vs 旧 `stockbin` 明细之和。"""

    bin_name: str
    goods_code: str
    ledger_qty: int
    legacy_qty: int

    @property
    def delta(self) -> int:
        return self.ledger_qty - self.legacy_qty


def reconcile_stockbin(tenant_id: str, stockbin_model) -> list[BinDiff]:
    """库位级对账：比单头计数更能定位问题（能指到具体库位）。"""
    staging_ids = set(
        BinModel.objects.filter(openid=tenant_id, is_staging=True).values_list("id", flat=True)
    )
    bin_name_by_id = dict(
        BinModel.objects.filter(openid=tenant_id).values_list("id", "bin_name")
    )
    code_by_sku = dict(
        GoodsModel.objects.filter(openid=tenant_id).values_list("id", "goods_code")
    )

    ledger: dict[tuple[str, str], int] = {}
    for row in (
        StockBalance.objects.filter(tenant_id=tenant_id)
        .values("bin_id", "sku_id")
        .annotate(total=Sum("qty"))
    ):
        if row["bin_id"] in staging_ids:
            continue
        bin_name = bin_name_by_id.get(row["bin_id"])
        code = code_by_sku.get(row["sku_id"])
        if bin_name is None or code is None:
            continue
        key = (bin_name, code)
        ledger[key] = ledger.get(key, 0) + int(row["total"] or 0)

    legacy: dict[tuple[str, str], int] = {}
    for row in (
        stockbin_model.objects.filter(openid=tenant_id)
        .values("bin_name", "goods_code")
        .annotate(total=Sum("goods_qty"))
    ):
        legacy[(row["bin_name"], row["goods_code"])] = int(row["total"] or 0)

    diffs: list[BinDiff] = []
    for key in set(ledger) | set(legacy):
        bin_name, code = key
        ledger_qty = ledger.get(key, 0)
        legacy_qty = legacy.get(key, 0)
        if ledger_qty != legacy_qty:
            diffs.append(BinDiff(bin_name, code, ledger_qty, legacy_qty))
    return sorted(diffs, key=lambda d: (d.bin_name, d.goods_code))


@dataclass(frozen=True)
class AllocationDiff:
    """预占超卖：承诺量超过了账面可用量。

    这一层错了不会立刻表现为盘点差异，但会让"还能卖多少"算错——
    等到客户下单发不出货时才发现，已经晚了一步。
    """

    sku_id: int
    goods_code: str
    active_qty: int
    available_qty: int

    @property
    def over_qty(self) -> int:
        return self.active_qty - self.available_qty


def reconcile_allocation(tenant_id: str) -> list[AllocationDiff]:
    """不变量：**未拣出的预占 <= 账面可用量（非暂存库位的合格可用）**。

    刻意用**批量查询**实现：逐 SKU 调 `_physical_available()` 会形成 N+1
    （实测 300 个 SKU 需 602 次查询、约 1.2 秒），SKU 上千后每天的对账会变成负担。
    本函数固定 3 次查询，与 SKU 数量无关。
    """
    from django.db.models import Sum

    from inventory.models import BLOCKING_ALLOCATION_STATES, StockAllocation

    active = {
        row["sku_id"]: int(row["total"] or 0)
        for row in (
            StockAllocation.objects.filter(
                tenant_id=tenant_id, state__in=BLOCKING_ALLOCATION_STATES
            ).values("sku_id").annotate(total=Sum("qty"))
        )
    }
    if not active:
        return []

    staging_ids = set(
        BinModel.objects.filter(openid=tenant_id, is_staging=True)
        .values_list("id", flat=True)
    )
    physical: dict[int, int] = {}
    for row in (
        StockBalance.objects.filter(
            tenant_id=tenant_id,
            quality_state="GOOD",
            business_state="FREE",
        )
        .exclude(bin_id__in=staging_ids)
        .values("sku_id")
        .annotate(total=Sum("qty"))
    ):
        physical[row["sku_id"]] = int(row["total"] or 0)

    code_by_sku = dict(
        GoodsModel.objects.filter(openid=tenant_id).values_list("id", "goods_code")
    )

    diffs: list[AllocationDiff] = []
    for sku_id, qty in active.items():
        available = physical.get(sku_id, 0)
        if qty > available:
            diffs.append(AllocationDiff(
                sku_id=sku_id,
                goods_code=code_by_sku.get(sku_id, ""),
                active_qty=qty,
                available_qty=available,
            ))
    return sorted(diffs, key=lambda d: d.goods_code)


@dataclass(frozen=True)
class DerivedDiff:
    """派生计数与实际值不一致。"""

    goods_code: str
    field: str
    expected: int
    actual: int

    @property
    def delta(self) -> int:
        return self.actual - self.expected


STAGE_SORTED_BIN = "__STAGE_SORTED__"
STAGE_PICKED_BIN = "__PICKED__"


def _staging_qty(tenant_id: str, warehouse_id: int | None, bin_name: str) -> dict[str, int]:
    """某个暂存位按商品汇总的余额（不区分质量/锁定，暂存位只有一个桶）。"""
    bin_obj = BinModel.objects.filter(openid=tenant_id, bin_name=bin_name).first()
    if bin_obj is None:
        return {}
    sku_to_code = dict(
        GoodsModel.objects.filter(openid=tenant_id).values_list("id", "goods_code")
    )
    qs = StockBalance.objects.filter(tenant_id=tenant_id, bin_id=bin_obj.id)
    if warehouse_id is not None:
        qs = qs.filter(warehouse_id=warehouse_id)
    result: dict[str, int] = {}
    for row in qs.values("sku_id").annotate(total=Sum("qty")):
        code = sku_to_code.get(row["sku_id"])
        if code:
            result[code] = int(row["total"] or 0)
    return result


def reconcile_derived(tenant_id: str, stocklist_model, warehouse_id: int | None = None) -> list[DerivedDiff]:
    """第五层：派生计数对账。

    :param warehouse_id: 多仓时限定仓库；单仓可传 None
    """
    from dn.models import DnDetailModel

    ledger, _unmapped = ledger_buckets(tenant_id)
    sorted_qty = _staging_qty(tenant_id, warehouse_id, STAGE_SORTED_BIN)
    picked_qty = _staging_qty(tenant_id, warehouse_id, STAGE_PICKED_BIN)

    # 预订单占用：未下达的明细
    dn_reserved: dict[str, int] = {}
    for row in (
        DnDetailModel.objects.filter(openid=tenant_id, dn_status=1, is_delete=False)
        .values("goods_code").annotate(total=Sum("goods_qty"))
    ):
        dn_reserved[row["goods_code"]] = int(row["total"] or 0)

    # 总持有量的口径：**账本全量，含所有暂存位**。
    # 依据是各写入点（详见 docs/architecture/02-stock-ledger.md）：
    #   ASN 建单就 `goods_qty += qty`（同时在途桶 +qty），取消时对称减回；
    #   分拣只按"收多/收少"增量（overage - shortage），正常收货不变；
    #   上架不变，发运 −qty。
    # 因此 goods_qty 从建单起就包含在途货，等于账本里所有库位之和
    # （__STAGE_ASN__ / PRE_LOAD / PRE_SORT / SORTED / __PICKED__ 都算）。
    from goods.models import ListModel as GoodsModel

    sku_to_code = dict(
        GoodsModel.objects.filter(openid=tenant_id).values_list("id", "goods_code")
    )
    total_by_code: dict[str, int] = {}
    for row in (
        StockBalance.objects.filter(tenant_id=tenant_id)
        .values("sku_id")
        .annotate(total=Sum("qty"))
    ):
        code = sku_to_code.get(row["sku_id"])
        if code:
            total_by_code[code] = total_by_code.get(code, 0) + int(row["total"] or 0)

    diffs: list[DerivedDiff] = []
    for legacy in stocklist_model.objects.filter(openid=tenant_id).values(
        "goods_code", "onhand_stock", "sorted_stock", "picked_stock", "dn_stock",
        "goods_qty",
    ):
        code = legacy["goods_code"]
        bucket = ledger.get(code, {})

        checks = (
            ("onhand_stock", sum(int(v) for v in bucket.values()), int(legacy["onhand_stock"] or 0)),
            ("sorted_stock", sorted_qty.get(code, 0), int(legacy["sorted_stock"] or 0)),
            ("picked_stock", picked_qty.get(code, 0), int(legacy["picked_stock"] or 0)),
            ("dn_stock", dn_reserved.get(code, 0), int(legacy["dn_stock"] or 0)),
            # 总持有量：发运的前置校验用的就是它，漂了会在某天突然拒绝发货
            (
                "goods_qty",
                total_by_code.get(code, 0),
                int(legacy["goods_qty"] or 0),
            ),
        )
        for field, expected, actual in checks:
            if expected != actual:
                diffs.append(DerivedDiff(goods_code=code, field=field,
                                         expected=expected, actual=actual))
    return diffs


@dataclass(frozen=True)
class CommitmentDiff:
    """承诺类计数与实际值不一致。"""

    goods_code: str
    field: str
    expected: int
    actual: int

    @property
    def delta(self) -> int:
        return self.actual - self.expected


def reconcile_commitments(tenant_id: str, stocklist_model) -> list[CommitmentDiff]:
    """第六层：`ordered_stock` / `pick_stock` 对账。

    - ordered：已下达、尚未生成拣货任务（明细 status=2）的预占量；
    - pick：未完成拣货任务的剩余量（计划 - 已拣）。
    """
    from django.db.models import F, Sum

    from dn.models import DnDetailModel, PickingListModel
    from inventory.models import AllocationState, StockAllocation

    code_by_sku = dict(
        GoodsModel.objects.filter(openid=tenant_id).values_list("id", "goods_code")
    )

    # 1) ordered：明细仍为 2（已下达）的预占
    ordered_details = set(
        DnDetailModel.objects.filter(
            openid=tenant_id, dn_status=2, is_delete=False
        ).values_list("id", flat=True)
    )
    ordered: dict[str, int] = {}
    for row in (
        StockAllocation.objects.filter(
            tenant_id=tenant_id, doc_type="dn",
            state=AllocationState.ALLOCATED.value,
            line_no__in=ordered_details,
        ).values("sku_id").annotate(total=Sum("qty"))
    ):
        code = code_by_sku.get(row["sku_id"])
        if code:
            ordered[code] = ordered.get(code, 0) + int(row["total"] or 0)

    # 2) pick：未完成任务的剩余量
    pick: dict[str, int] = {}
    for row in (
        PickingListModel.objects.filter(
            openid=tenant_id, picking_status=0
        ).values("goods_code").annotate(remaining=Sum(F("pick_qty") - F("picked_qty")))
    ):
        pick[row["goods_code"]] = int(row["remaining"] or 0)

    diffs: list[CommitmentDiff] = []
    for legacy in stocklist_model.objects.filter(openid=tenant_id).values(
        "goods_code", "ordered_stock", "pick_stock"
    ):
        code = legacy["goods_code"]
        checks = (
            ("ordered_stock", ordered.get(code, 0), int(legacy["ordered_stock"] or 0)),
            ("pick_stock", pick.get(code, 0), int(legacy["pick_stock"] or 0)),
        )
        for field, expected, actual in checks:
            if expected != actual:
                diffs.append(CommitmentDiff(goods_code=code, field=field,
                                            expected=expected, actual=actual))
    return diffs
