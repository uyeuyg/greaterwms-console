"""DN 分配（2→3）：按规划生成拣货任务，把"已下达"转成"拣货中"。

对应旧实现 `DnOrderReleaseViewSet.create`（440 行、3×3 分支、边算边改、隐式拆单）。
本模块按 `domain/dn_allocation.plan_line()` 的规划结果落地，行为差异明确记为：

| 项 | 旧实现 | 本实现 |
|---|---|---|
| 订单需求量 `goods_qty` | 被实拣量覆盖 | **不动** |
| 缺货 | 现场新建欠货 DN，并扣减本单数量/金额 | **不建单**，缺货量由调用方从规划结果取 |
| `back_order_stock` | 一处绝对赋值、一处累加 | **不在本步改动**（N2） |
| `can_order_stock` | 某些分支又扣一次（N4） | **不动**（1→2 已按可拣量扣过） |

计数移动只有三项，依据 `03-dn-outbound.md §6.1` 的 2→3 行：
`ordered_stock -= 可拣量`、`pick_stock += 可拣量`、`stockbin.pick_qty += 可拣量`。
"""

from binset.models import ListModel as BinModel
from dn.models import DnDetailModel, PickingListModel
from stock.models import StockBinModel as StockBin
from stock.models import StockListModel as StockList
from utils.md5 import Md5

from domain.errors import PreconditionFailed

__all__ = ["create_picking_tasks"]


def create_picking_tasks(
    *, tenant_id: str, doc, plans, staff_name: str
) -> list[dict]:
    """把规划落成拣货任务并移动 2→3 的计数。

    :param plans: [(detail, PlanLine), ...]，来自 `release.build_plans`
    :returns: [{goods_code, detail_id, picks: [...], backorder_qty}]
    """
    if PickingListModel.objects.filter(openid=tenant_id, dn_code=doc.dn_code).exists():
        raise PreconditionFailed(f"该单已生成拣货任务: {doc.dn_code}")

    summary: list[dict] = []
    for detail, plan in plans:
        picked = plan.picked_qty

        stock = (
            StockList.objects.select_for_update()
            .filter(openid=tenant_id, goods_code=str(detail.goods_code))
            .first()
        )
        if stock is None:
            raise PreconditionFailed(f"库存记录不存在: {detail.goods_code}")

        if picked > 0:
            if int(stock.ordered_stock) < picked:
                raise PreconditionFailed(
                    f"已下达计数不足: {detail.goods_code} ordered={stock.ordered_stock}, 需要 {picked}"
                )
            stock.ordered_stock = int(stock.ordered_stock) - picked
            stock.pick_stock = int(stock.pick_stock) + picked
            stock.save(update_fields=["ordered_stock", "pick_stock", "update_time"])

            for pick in plan.picks:
                bin_obj = BinModel.objects.filter(
                    openid=tenant_id, bin_name=pick.bin_name
                ).first()
                if bin_obj is None:
                    raise PreconditionFailed(f"库位不存在: {pick.bin_name}")

                # 库位级"预拣"：只标记，不动在库量（在库量到 3→4 才减）
                rows = StockBin.objects.select_for_update().filter(
                    openid=tenant_id, bin_name=pick.bin_name,
                    goods_code=str(detail.goods_code),
                )
                row = rows.order_by("id").first()
                if row is None:
                    raise PreconditionFailed(
                        f"库位明细不存在: {pick.bin_name}/{detail.goods_code}"
                    )
                row.pick_qty = int(row.pick_qty) + pick.qty
                row.save(update_fields=["pick_qty", "update_time"])

                PickingListModel.objects.create(
                    openid=tenant_id,
                    dn_code=doc.dn_code,
                    bin_name=pick.bin_name,
                    goods_code=str(detail.goods_code),
                    pick_qty=pick.qty,
                    picked_qty=0,
                    picking_status=0,
                    creater=str(staff_name),
                    t_code=Md5.md5(str(pick.bin_name)),
                )

        summary.append({
            "detail_id": detail.id,
            "goods_code": plan.goods_code,
            "picks": [{"bin_name": p.bin_name, "qty": p.qty} for p in plan.picks],
            "backorder_qty": plan.backorder_qty,
        })

    DnDetailModel.objects.filter(
        openid=tenant_id, dn_code=doc.dn_code, dn_status=2, is_delete=False,
    ).update(dn_status=3)

    return summary
