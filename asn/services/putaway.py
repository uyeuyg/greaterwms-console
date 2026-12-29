"""上架（4→5）的应用服务：账本为准，旧字段同事务双写。

为什么双写而不是只写账本：
旧前端与导出仍读 `stocklist` 的 15 个桶与 `stockbin` 明细。贸然只写账本，页面会立刻"看不见货"。
所以过渡期两者同写、同事务提交；账本是权威，旧字段由同一笔业务顺带维护，
并由 `inventory/services/projection.py` 的每日对账验证两者是否一致。

与旧实现的差异（均为有意）：
1. 上架数量超过"实际到货 - 已上架"时抛 422，不再返回 500；
2. 暂存库位不存在时明确报错，而不是默默把 `sorted_stock` 减成负数；
3. 库存转移走账本（可追溯每一次移动的来源与去向），旧计数只是投影。
"""

from binset.models import ListModel as BinModel
from cyclecount.models import CyclecountModeDayModel as CyclecountDay
from cyclecount.models import QTYRecorder as QtyRecorder
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from goods.models import ListModel as GoodsModel
from stock.models import StockBinModel as StockBin
from stock.models import StockListModel as StockList
from utils.md5 import Md5

from asn.models import AsnDetailModel, AsnListModel
from domain.errors import PreconditionFailed
from domain.stock import BusinessState, QualityState, StockRef, Transfer
from inventory.services.transfers import transfer

__all__ = ["STAGE_SORTED_BIN", "putaway_lines"]

STAGE_SORTED_BIN = "__STAGE_SORTED__"

# 库位属性 -> (质量, 锁定)，与 inventory/services/putaway.py 保持一致
from domain.buckets import BIN_PROPERTY_STATE as _BIN_STATE
_FALLBACK = (QualityState.GOOD, BusinessState.HOLD)

# (质量, 锁定) -> 旧的计数桶字段
from domain.buckets import STATE_TO_LEGACY_FIELD as _LEGACY_FIELD


def _ref(warehouse_id: int, bin_id: int, sku_id: int, quality, business) -> StockRef:
    return StockRef(
        warehouse_id=warehouse_id, bin_id=bin_id, sku_id=sku_id, batch_id=None,
        quality=quality, business=business,
    )


def putaway_lines(*args, **kwargs):
    """对外入口：**自带事务**。

    调用方不必再包 `transaction.atomic()`（包了就是嵌套 savepoint，无害）。
    这样无论从视图、命令还是脚本调用，中途异常都不会留下半截数据。
    """
    with transaction.atomic():
        return _putaway_lines(*args, **kwargs)

def _putaway_lines(
    *,
    tenant_id: str,
    warehouse_id: int,
    doc: AsnListModel,
    lines: list[dict],
    bin_obj: BinModel,
    operator_id: str,
    staff_name: str,
    request_id: str | None = None,
) -> list[dict]:
    """把若干行货物从分拣暂存区上架到指定库位。

    :param lines: [{"goods_code": str, "qty": int}, ...]
    :param bin_obj: 目标库位（由调用方按 bin_name 解析并校验存在）
    :returns: 每行的结算摘要
    """
    stage = BinModel.objects.filter(openid=tenant_id, bin_name=STAGE_SORTED_BIN).first()
    if stage is None:
        raise PreconditionFailed(
            "分拣暂存库位不存在：请先执行期初结转或上架前准备，避免凭旧计数硬减"
        )

    quality, business = _BIN_STATE.get(str(bin_obj.bin_property or ""), _FALLBACK)
    legacy_field = _LEGACY_FIELD[(quality, business)]

    results: list[dict] = []
    for line in lines:
        code = str(line.get("goods_code") or "")
        try:
            qty = int(line.get("qty"))
        except (TypeError, ValueError):
            raise PreconditionFailed(f"上架数量必须是整数: {line!r}") from None
        if qty <= 0:
            raise PreconditionFailed("上架数量必须大于 0")

        detail = (
            AsnDetailModel.objects.select_for_update()
            .filter(openid=tenant_id, asn_code=doc.asn_code, goods_code=code, asn_status=4,
                    is_delete=False)
            .first()
        )
        if detail is None:
            raise PreconditionFailed(f"待上架明细不存在或已完成: {code}")

        already = int(detail.sorted_qty)
        actual = int(detail.goods_actual_qty)
        remaining = actual - already - qty
        if remaining < 0:
            raise PreconditionFailed(
                f"上架数量超出实际到货: {code} 实际 {actual}，已上架 {already}，本次 {qty}"
            )

        goods = GoodsModel.objects.filter(
            openid=tenant_id, goods_code=code, is_delete=False
        ).first()
        if goods is None:
            raise PreconditionFailed(f"商品主数据不存在: {code}")
        stock = StockList.objects.select_for_update().filter(
            openid=tenant_id, goods_code=code
        ).first()
        if stock is None:
            raise PreconditionFailed(f"库存记录不存在: {code}")

        # 1) 账本：分拣暂存区 -> 目标库位（状态由库位属性决定）
        record = transfer(
            tenant_id=tenant_id,
            move=Transfer(
                src=_ref(warehouse_id, stage.id, goods.id,
                         QualityState.GOOD, BusinessState.FREE),
                dst=_ref(warehouse_id, bin_obj.id, goods.id, quality, business),
                qty=qty,
            ),
            ref_type="putaway",
            ref_no=doc.asn_code,
            ref_line_no=detail.id,
            operator_id=operator_id,
            # 键的稳定性决定"重试是否重复执行"：
            # - 有 request_id（新前端/扫码枪会带）-> 同一请求重放必命中；
            # - 没有时退回含"已上架量"的组合键：重试会被当成新操作（已知限制，见文档）。
            idempotency_key=(
                f"putaway:{tenant_id}:{request_id}" if request_id
                else f"putaway:{tenant_id}:{doc.asn_code}:{detail.id}:{already}:{qty}:{bin_obj.id}"
            ),
        )

        if getattr(record, "replayed", False):
            # 幂等重放：账本与旧表都已改过，本行只组装返回，绝不再动数据。
            results.append({"goods_code": code, "qty": 0, "replayed": True,
                            "bin_name": bin_obj.bin_name})
            continue

        # 2) 旧字段投影（同事务；账本为权威）
        stock.sorted_stock = int(stock.sorted_stock) - qty
        stock.onhand_stock = int(stock.onhand_stock) + qty
        setattr(stock, legacy_field, int(getattr(stock, legacy_field)) + qty)
        stock.save(update_fields=["sorted_stock", "onhand_stock", legacy_field, "update_time"])

        if bin_obj.bin_property == "Damage":
            detail.goods_damage_qty = int(detail.goods_damage_qty) + qty

        # 3) 旧库位明细与流水（保持既有页面/导出可用）
        #    先取"当前库位总量"，供第 4 步盘点基准使用——必须在写入新行之前取，
        #    否则本次数量会被计算两次（此处曾出错，测试 test_day_cyclecount_* 覆盖）。
        bin_stock = (
            StockBin.objects.filter(
                openid=tenant_id, bin_name=bin_obj.bin_name, goods_code=code
            ).aggregate(total=Sum("goods_qty"))["total"]
            or 0
        )
        store_code = Md5.md5(str(code))
        StockBin.objects.create(
            openid=tenant_id, bin_name=bin_obj.bin_name, goods_code=code,
            goods_desc=stock.goods_desc, goods_qty=qty,
            bin_size=bin_obj.bin_size, bin_property=bin_obj.bin_property,
            t_code=store_code, create_time=doc.create_time,
        )
        QtyRecorder.objects.create(
            openid=tenant_id, mode_code=doc.asn_code, bin_name=bin_obj.bin_name,
            goods_code=code, goods_desc=stock.goods_desc, goods_qty=qty,
            store_code=store_code, creater=staff_name,
        )

        # 4) 盘点日记录：口径为「该库位该商品当前总量 + 本次」，
        #    即盘点基准数量，而不是"当日累计入库量"。此处沿用旧实现口径，不另创新解释。
        #    注意顺序：必须在写入新 stockbin 行之前计算，否则会把自己算进去两次。
        today = timezone.now().date()
        base_qty = int(bin_stock) + qty
        day_line = CyclecountDay.objects.filter(
            openid=tenant_id, bin_name=bin_obj.bin_name, goods_code=code,
            create_time__gte=today,
        ).first()
        if day_line is None:
            CyclecountDay.objects.create(
                openid=tenant_id, bin_name=bin_obj.bin_name, goods_code=code,
                goods_qty=base_qty, creater=staff_name, t_code=Md5.md5(str(bin_obj.bin_name)),
            )
        else:
            CyclecountDay.objects.filter(pk=day_line.pk).update(goods_qty=base_qty)

        # 5) 明细推进
        detail.sorted_qty = already + qty
        if remaining == 0:
            detail.asn_status = 5
        detail.save(update_fields=["sorted_qty", "asn_status", "goods_damage_qty", "update_time"])

        if bin_obj.empty_label:
            BinModel.objects.filter(pk=bin_obj.pk).update(empty_label=False)

        results.append({
            "goods_code": code,
            "qty": qty,
            "detail_status": detail.asn_status,
            "legacy_field": legacy_field,
        })

    return results
