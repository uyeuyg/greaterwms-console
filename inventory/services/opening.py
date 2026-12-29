"""期初结转：把旧系统的库存搬进账本（幂等，可重复执行）。

旧系统把库存放在两类地方：
1. `stocklist` 的计数桶（asn / pre_load / pre_sort / sorted）——**没有库位**，只是阶段计数；
2. `stockbin` 的逐库位明细——有库位、有数量，是真正的在库。

因此结转分两路：

| 旧来源 | 去向 | 说明 |
|---|---|---|
| `stocklist.sorted_stock` 等阶段桶 | 对应**暂存虚拟库位** | 阶段尚未上架，`is_staging=True`，不计入在库 |
| `stockbin` 明细 | **真实库位** | 状态由 `bin_property` 决定（同属性映射） |

`ordered/pick/picked/dn/back_order` **不结转**：它们是承诺与占用，不是库存，
属于分配模型（`stock_allocation`）的范畴，硬塞进库存账本会造成重复计数。

幂等键按「租户 + 旧字段/旧行」生成，重复执行不会重复入库。
"""

from binset.models import ListModel as BinModel
from goods.models import ListModel as GoodsModel
from inventory.models import StockMove
from inventory.services.transfers import transfer
from stock.models import StockBinModel, StockListModel
from domain.stock import QualityState, BusinessState, StockRef, Transfer

__all__ = ["seed_opening_balance", "STAGE_FIELDS"]

# 旧字段 -> 暂存库位名
STAGE_FIELDS = {
    "asn_stock": "__STAGE_ASN__",
    "pre_load_stock": "__STAGE_PRE_LOAD__",
    "pre_sort_stock": "__STAGE_PRE_SORT__",
    "sorted_stock": "__STAGE_SORTED__",
    # 已拣未发：货已离开货架、还没出库，物理上就在暂存区。
    # 少了这一项，迁移后 picked_stock>0 的租户会永远对不上（第六层会报出来）。
    "picked_stock": "__PICKED__",
}

_BIN_STATE = {
    "Normal": (QualityState.GOOD, BusinessState.FREE),
    "Inspection": (QualityState.QC, BusinessState.HOLD),
    "Holding": (QualityState.GOOD, BusinessState.HOLD),
    "Damage": (QualityState.REJECT, BusinessState.HOLD),
}


def _stage_bin(tenant_id: str, name: str) -> BinModel:
    obj, _ = BinModel.objects.get_or_create(
        openid=tenant_id,
        bin_name=name,
        defaults=dict(
            bin_size="", bin_property="Normal", empty_label=False,
            creater="opening", bar_code="", is_staging=True,
            is_pick_face=False, distance_rank=0, zone_id=None, capacity=None,
        ),
    )
    return obj


def _ref(warehouse_id: int, bin_id: int, sku_id: int, prop: str = "Normal") -> StockRef:
    quality, business = _BIN_STATE.get(str(prop or ""), (QualityState.GOOD, BusinessState.HOLD))
    return StockRef(
        warehouse_id=warehouse_id, bin_id=bin_id, sku_id=sku_id, batch_id=None,
        quality=quality, business=business,
    )


def seed_opening_balance(*, tenant_id: str, warehouse_id: int, operator_id: str) -> dict:
    """执行期初结转，返回统计（已结转/已存在/跳过）。"""
    report = {"staged": 0, "binned": 0, "skipped": []}

    code_by_sku = dict(
        GoodsModel.objects.filter(openid=tenant_id).values_list("id", "goods_code")
    )
    sku_by_code = {v: k for k, v in code_by_sku.items()}

    # 一、阶段桶 -> 暂存虚拟库位
    for row in StockListModel.objects.filter(openid=tenant_id).values(
        "goods_code", *STAGE_FIELDS.keys()
    ):
        code = row["goods_code"]
        sku_id = sku_by_code.get(code)
        for field, bin_name in STAGE_FIELDS.items():
            qty = int(row.get(field) or 0)
            if qty <= 0:
                continue
            if sku_id is None:
                report["skipped"].append({"goods_code": code, "field": field, "why": "商品主数据缺失"})
                continue
            stage = _stage_bin(tenant_id, bin_name)
            key = f"opening:{tenant_id}:{field}:{code}"
            if StockMove.objects.filter(tenant_id=tenant_id, idempotency_key=key).exists():
                continue
            transfer(
                tenant_id=tenant_id,
                move=Transfer(src=None, dst=_ref(warehouse_id, stage.id, sku_id, stage.bin_property), qty=qty),
                ref_type="opening", ref_no=f"OPENING-{field}",
                operator_id=operator_id, idempotency_key=key,
            )
            report["staged"] += 1

    # 二、库位明细 -> 真实库位
    for row in StockBinModel.objects.filter(openid=tenant_id).values(
        "id", "bin_name", "goods_code", "goods_qty", "bin_property"
    ):
        qty = int(row["goods_qty"] or 0)
        if qty <= 0:
            continue
        code = row["goods_code"]
        sku_id = sku_by_code.get(code)
        if sku_id is None:
            report["skipped"].append({"goods_code": code, "stockbin_id": row["id"], "why": "商品主数据缺失"})
            continue
        bin_obj = BinModel.objects.filter(openid=tenant_id, bin_name=row["bin_name"]).first()
        if bin_obj is None:
            report["skipped"].append({"goods_code": code, "stockbin_id": row["id"], "why": "库位不存在"})
            continue
        key = f"opening:{tenant_id}:stockbin:{row['id']}"
        if StockMove.objects.filter(tenant_id=tenant_id, idempotency_key=key).exists():
            continue
        transfer(
            tenant_id=tenant_id,
            move=Transfer(src=None, dst=_ref(warehouse_id, bin_obj.id, sku_id, row["bin_property"]), qty=qty),
            ref_type="opening", ref_no="OPENING-STOCKBIN",
            operator_id=operator_id, idempotency_key=key,
        )
        report["binned"] += 1

    return report
