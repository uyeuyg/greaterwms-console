"""DN 签收（5→6）：记录实收、多收、少收与破损。

旧实现 `DnPODViewSet.create` 的 6 个分支已由 `domain/dn_receipt.classify_receipt()` 取代。
本服务只写"收货结果"，**不动库存**——货在 4→5 已经出库，签收是客户侧确认。

旧实现的问题（记入 03-dn-outbound.md）：

| 编号 | 行为 | 后果 |
|---|---|---|
| N13 | 先 `qs.dn_status = 6` 再逐行校验，校验失败抛错 | 状态已改（无事务），单据显示"已签收"但数据未写 |
| N14 | 六个分支各写一遍三行赋值 | 改漏一处即出现"有破损时算多收"的自相矛盾 |
| N15 | 直接用 `goodsData[i]['intransit_qty']` 当作**实收量** | 字段名与语义相反，阅读者必然误解 |
"""

from dn.models import DnDetailModel

from domain.dn_receipt import classify_receipt
from domain.errors import PreconditionFailed

__all__ = ["confirm_receipt"]


def confirm_receipt(*, tenant_id: str, doc, lines: list[dict]) -> dict:
    """按明细记录签收结果。

    :param lines: [{"goods_code": str, "delivery_actual_qty" 或 "intransit_qty": int,
                    "delivery_damage_qty": int}]
    """
    if not lines:
        raise PreconditionFailed("没有待签收的明细行")

    exact = short = more = damage_total = 0
    summary: list[dict] = []

    for line in lines:
        goods_code = str(line.get("goods_code") or "")
        detail = DnDetailModel.objects.select_for_update().filter(
            openid=tenant_id, dn_code=doc.dn_code, goods_code=goods_code,
            dn_status=5, is_delete=False,
        ).first()
        if detail is None:
            raise PreconditionFailed(f"待签收明细不存在: {goods_code}")

        # 旧前端把实收量放在 intransit_qty 里（N15），两种字段名都接受
        raw_actual = line.get("delivery_actual_qty")
        if raw_actual is None:
            raw_actual = line.get("intransit_qty")
        try:
            actual = int(raw_actual)
            dmg = int(line.get("delivery_damage_qty") or 0)
        except (TypeError, ValueError):
            raise PreconditionFailed(f"签收数量格式错误: {line!r}") from None

        try:
            result = classify_receipt(int(detail.intransit_qty), actual, dmg)
        except ValueError as exc:
            raise PreconditionFailed(f"{goods_code}: {exc}") from exc

        detail.delivery_actual_qty = result.actual
        detail.delivery_more_qty = result.more
        detail.delivery_shortage_qty = result.shortage
        detail.delivery_damage_qty = result.damage
        detail.dn_status = 6
        detail.save(update_fields=[
            "delivery_actual_qty", "delivery_more_qty", "delivery_shortage_qty",
            "delivery_damage_qty", "dn_status", "update_time",
        ])

        if result.kind == "exact":
            exact += 1
        elif result.kind == "short":
            short += 1
        else:
            more += 1
        damage_total += result.damage
        summary.append({
            "goods_code": goods_code,
            "intransit": result.intransit,
            "actual": result.actual,
            "more": result.more,
            "shortage": result.shortage,
            "damage": result.damage,
            "kind": result.kind,
        })

    return {"doc_no": doc.dn_code, "exact": exact, "short": short,
            "more": more, "damage": damage_total, "lines": summary}
