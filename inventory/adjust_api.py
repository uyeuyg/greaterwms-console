"""受控的盘点调账 HTTP 入口（v2 风格）：`POST /inventory/adjust/`。

## 为什么要新增这个入口

盘点调账原来**只有命令行**（`manage.py adjust_inventory`），AI 走不到；
用户此前要求"AI 和真人能干的都能干"，并对"是否新增受控接口"回了"你看着办"。
所以按**最薄的包装**新增：不重写任何账务逻辑，只做鉴权/参数/干跑，然后把活交给
同一个服务 `inventory.services.adjustment.adjust_to_actual`——该函数已有原因必填、
操作人必填、库位/商品/仓库校验、账本记账与幂等键。

## 边界（和 CLI 完全一致）

- 必填：库位名、商品编码、实盘数量、**原因**、操作人（取 OPERATOR 头，缺失则拒绝）；
- `dry_run=true` 只算差额不落库（与 CLI `--dry-run` 同样的只读预览）；
- 不做"批量按盘点单自动调账"（D6 明确禁止：盘点本身可能错）。

## 挂载

独立模块 `inventory/adjust_api.py`，在 `greaterwms/urls.py` 加一行；不改任何既有视图。
"""

from __future__ import annotations

import json

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from domain.buckets import field_of_state, state_of_bin_property
from domain.errors import DomainError
from inventory.models import StockBalance
from inventory.services.adjustment import adjust_to_actual
from utils.auth import Authtication


def _err(detail: str, status: int = 400):
    return JsonResponse({"detail": detail, "status_code": status}, status=200)


@csrf_exempt
@require_http_methods(["POST"])
def adjust_stock(request):
    auth = Authtication()
    try:
        ok, user = auth.authenticate(request)
    except Exception as exc:  # noqa: BLE001 - 统一成 200 + body.status_code 的既有约定
        return _err(str(getattr(exc, "detail", exc)), 401)
    if not ok:
        return _err("缺少或无效的 TOKEN", 401)
    tenant = str(user.openid)

    try:
        body = json.loads(request.body.decode() or "{}")
    except ValueError:
        return _err("请求体必须是 JSON")

    operator = str(request.META.get("HTTP_OPERATOR") or "").strip()
    if not operator:
        return _err("必须带 OPERATOR 头（操作人）", 403)

    bin_name = str(body.get("bin") or "").strip()
    goods_code = str(body.get("goods_code") or "").strip()
    reason = str(body.get("reason") or "").strip()
    dry_run = bool(body.get("dry_run", False))
    try:
        actual = int(body.get("actual_qty"))
    except (TypeError, ValueError):
        return _err("actual_qty 必须是整数")

    missing = [k for k, v in (("bin", bin_name), ("goods_code", goods_code),
                              ("reason", reason)) if not v]
    if missing:
        return _err("缺少必填字段：" + "、".join(missing), 422)
    if actual < 0:
        return _err("实盘数量不能为负", 422)

    if dry_run:
        # 只读预览：按账本现算差额，不写任何东西（与 CLI --dry-run 同义）
        from binset.models import ListModel as BinModel
        from goods.models import ListModel as GoodsModel

        bin_obj = BinModel.objects.filter(openid=tenant, bin_name=bin_name).first()
        goods = GoodsModel.objects.filter(openid=tenant, goods_code=goods_code).first()
        if bin_obj is None or goods is None:
            return _err("库位或商品不存在", 404)
        quality, business = state_of_bin_property(bin_obj.bin_property)
        row = StockBalance.objects.filter(
            tenant_id=tenant, bin_id=bin_obj.id, sku_id=goods.id,
            quality_state=getattr(quality, "value", quality),
            business_state=getattr(business, "value", business),
        ).first()
        before = int(row.qty) if row else 0
        return JsonResponse({"dry_run": True, "before": before, "after": actual,
                             "diff": actual - before,
                             "bucket": field_of_state(quality, business)})

    try:
        result = adjust_to_actual(
            tenant_id=tenant, bin_name=bin_name, goods_code=goods_code,
            actual_qty=actual, reason=reason, operator_id=operator,
            warehouse_id=body.get("warehouse_id") or None,
        )
    except DomainError as exc:
        return _err(str(exc), getattr(exc, "http_status", 422) or 422)

    return JsonResponse(result)
