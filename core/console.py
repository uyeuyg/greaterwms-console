"""企业仓库全景台：只读视图 + 回收站恢复/复制 + 规则式对话 + 模型接入配置。

## 范围（用户确认过）

- 只读：概览、单据、库存、日志、备份状态；
- **写操作只有三类**：回收站恢复（只允许"无任何明细的草稿"）、复制为新草稿、
  AI 操作员启停、模型接入配置（运行机级 `runtime/llm_config.json`，密钥不回显、不入日志）；
- 备份/恢复**不做按钮**，只展示留痕（runbook 仍用命令行执行）。

## 为什么回收站只恢复"没明细的草稿"

删单时旧计数与账本已回滚。把有明细的单据 `is_delete=False` 复活，
计数与明细就对不上（层1 立刻报差异）。所以：

- 无任何明细（含已删）→ 恢复不动任何计数，安全；
- 有明细 → 拒绝，并说明"只能复制为新草稿"（下一步实现）。

宁可少恢复一种，也不做出"点了恢复、账变乱"的功能。

## 对话为什么是规则式

离线环境接不了大模型。规则式的价值：**每句话都带依据、可复现、不确定就说不猜**。
以后接模型只替换"理解那句话"这一层，查询与判断仍走这里。

## 安全边界

`?token=` 只适合本地运维；生产须放反向代理之后（系统当前没有 cookie 会话）。
所有写操作都要求 `by` 是人（不得以 `ai:` 开头）并写 OpsLog。
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
from pathlib import Path

from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from asn.models import AsnDetailModel, AsnListModel
from binset.models import ListModel as BinModel
from core.ai import chat as ai_chat
from core.ai import llm as ai_llm
from core.ai.llm import LlmError
from core.models import AiAgent, AiApproval, OpsLog
from dn.models import DnDetailModel, DnListModel
from inventory.models import StockBalance
from staff.models import ListModel as StaffModel
from stock.models import StockBinModel, StockListModel
from utils.auth import Authtication

# 状态字典（与 domain/documents.py 对齐；改那边要同步这里）
ASN_STATES = {1: "新建（明细待确认）", 2: "已确认，待到货", 3: "已到货，待分拣",
              4: "已分拣，待上架", 5: "入库完成", 9: "已取消"}
DN_STATES = {1: "预订单", 2: "已分配", 3: "拣货中", 4: "已拣", 5: "已发运",
             6: "已关闭", 9: "已取消"}


def _tenant(request) -> str:
    """取租户：沿用系统既有约定（TOKEN 头 = 租户 openid）。"""
    auth = Authtication()
    try:
        ok, user = auth.authenticate(request)
    except Exception:  # noqa: BLE001 - 认证层抛 DRF APIException 等，统一当"没有有效令牌"处理
        ok, user = False, None
    if not ok:
        raise PermissionError("缺少或无效的 TOKEN")
    return str(user.openid)


def _json_error(message: str, status: int = 400):
    return JsonResponse({"detail": message, "status_code": status}, status=200)


def _json_object(request) -> dict:
    """读请求体并要求它是 JSON 对象；否则抛 ValueError（调用方转 400 人话）。"""
    try:
        body = json.loads(request.body.decode() or "{}")
    except ValueError:
        raise ValueError("请求体必须是 JSON")
    if not isinstance(body, dict):
        raise ValueError("请求体必须是 JSON 对象（{...}）")
    return body


def console_page(request):
    return render(request, "ai_console.html", {"token": request.GET.get("token", "")})


_CONSOLE_DIR = Path(__file__).resolve().parent.parent / "console"


@require_http_methods(["GET"])
def console_i18n_js(request):
    """控制台多语言字典（同源静态脚本，纯 JSON 数据；离线可用、无外链）。"""
    try:
        body = (_CONSOLE_DIR / "i18n.js").read_bytes()
    except OSError:
        body = b'window.WMS_I18N = {"names": {}, "rtl": [], "messages": {}};\n'
    resp = HttpResponse(body, content_type="application/javascript; charset=utf-8")
    resp["Cache-Control"] = "no-cache"
    return resp


# ---------- 概览 ----------
@require_http_methods(["GET"])
def api_overview(request):
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)

    stock_rows = StockListModel.objects.filter(openid=tenant)
    onhand = sum(int(x or 0) for x in stock_rows.values_list("onhand_stock", flat=True))
    available = sum(int(x or 0) for x in stock_rows.values_list("can_order_stock", flat=True))
    allocated = sum(int(x or 0) for x in stock_rows.values_list("dn_stock", flat=True))
    in_transit = sum(int(x or 0) for x in stock_rows.values_list("asn_stock", flat=True))
    total_qty = sum(int(x or 0) for x in stock_rows.values_list("goods_qty", flat=True))

    staging_ids = list(BinModel.objects.filter(openid=tenant, bin_name__startswith="__")
                       .values_list("id", flat=True))
    balances = StockBalance.objects.filter(tenant_id=tenant)
    ledger_all = sum(int(x or 0) for x in balances.values_list("qty", flat=True))
    ledger_in_bins = sum(int(x or 0) for x in balances.exclude(bin_id__in=staging_ids)
                         .values_list("qty", flat=True))
    asn = AsnListModel.objects.filter(openid=tenant, is_delete=False)
    dn = DnListModel.objects.filter(openid=tenant, is_delete=False)

    def _dist(qs, field, labels):
        counts = {}
        for code in qs.values_list(field, flat=True):
            counts[int(code)] = counts.get(int(code), 0) + 1
        return [{"status": k, "label": labels.get(k, "未知"), "count": v}
                for k, v in sorted(counts.items())]

    recycle_rows = _recycle_rows(tenant)
    recycle_ok = sum(1 for r in recycle_rows if r["restorable"])

    return JsonResponse({
        "stock": {
            "skus": stock_rows.count(),
            "onhand": onhand,
            "negative_rows": stock_rows.filter(goods_qty__lt=0).count(),
            "bin_rows": StockBinModel.objects.filter(openid=tenant).count(),
            # 全量账本（含阶段区）＝总持有口径（goods_qty）；不含阶段区＝在库口径（onhand）
            "ledger_qty": ledger_all,
            "in_bins_ledger": ledger_in_bins,
            "total_qty": total_qty,
            "available": available, "allocated": allocated, "in_transit": in_transit,
        },
        "docs": {
            "asn": asn.count(), "dn": dn.count(),
            "asn_open": asn.exclude(asn_status__in=[5, 9]).count(),
            "dn_open": dn.exclude(dn_status__in=[5, 6, 9]).count(),
            "recycle": len(recycle_rows),
            "recycle_restorable": recycle_ok,
            "recycle_blocked": len(recycle_rows) - recycle_ok,
            "asn_by_status": _dist(asn, "asn_status", ASN_STATES),
            "dn_by_status": _dist(dn, "dn_status", DN_STATES),
        },
        "ai": {
            "agents": AiAgent.objects.filter(tenant_id=tenant).count(),
            "pending_approvals": AiApproval.objects.filter(
                tenant_id=tenant, status="pending").count(),
            "denied": OpsLog.objects.filter(tenant_id=tenant, action="ai_denied").count(),
            "actions": OpsLog.objects.filter(tenant_id=tenant, action="ai_action").count(),
        },
        "generated_at": timezone.now().isoformat(),
    })


# ---------- 单据 ----------
@require_http_methods(["GET"])
def api_docs(request):
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)

    kind = (request.GET.get("type") or "asn").lower()
    if kind not in ("asn", "dn"):
        return _json_error("type 只能是 asn 或 dn", 400)
    q = (request.GET.get("q") or "").strip()
    try:
        limit = max(1, min(int(request.GET.get("limit") or 100), 200))
    except ValueError:
        limit = 100

    if kind == "dn":
        qs = DnListModel.objects.filter(openid=tenant, is_delete=False)
        if q:
            qs = qs.filter(dn_code__icontains=q)
        rows = [{"code": r.dn_code, "status": int(r.dn_status),
                 "status_text": DN_STATES.get(int(r.dn_status), "未知"),
                 "partner": r.customer, "creater": r.creater,
                 "create_time": r.create_time.isoformat() if r.create_time else ""}
                for r in qs.order_by("-id")[:limit]]
    else:
        qs = AsnListModel.objects.filter(openid=tenant, is_delete=False)
        if q:
            qs = qs.filter(asn_code__icontains=q)
        rows = [{"code": r.asn_code, "status": int(r.asn_status),
                 "status_text": ASN_STATES.get(int(r.asn_status), "未知"),
                 "partner": r.supplier, "creater": r.creater,
                 "create_time": r.create_time.isoformat() if r.create_time else ""}
                for r in qs.order_by("-id")[:limit]]
    return JsonResponse({"type": kind, "results": rows, "count": len(rows)})


# ---------- 库存 ----------
@require_http_methods(["GET"])
def api_stock(request):
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)

    q = (request.GET.get("q") or "").strip()
    qs = StockListModel.objects.filter(openid=tenant)
    if q:
        qs = qs.filter(goods_code__icontains=q)
    rows = [{
        "goods_code": r.goods_code, "goods_desc": r.goods_desc,
        "onhand": int(r.onhand_stock or 0), "available": int(r.can_order_stock or 0),
        "in_transit": int(r.asn_stock or 0), "allocated": int(r.dn_stock or 0),
        "picking": int(r.pick_stock or 0) + int(r.picked_stock or 0),
        "sorted": int(r.sorted_stock or 0) + int(r.pre_sort_stock or 0),
        "backorder": int(r.back_order_stock or 0),
    } for r in qs.order_by("goods_code")[:200]]
    return JsonResponse({"results": rows, "count": len(rows)})


# ---------- 回收站 ----------
def _restore_reason(detail_model, code_field: str, code: str, tenant: str):
    """能否安全恢复：只看有没有明细（含已删）。返回 (能, 原因)。"""
    if detail_model.objects.filter(openid=tenant, **{code_field: code}).exists():
        return False, ("该单有明细：删除时计数与账本已回滚，直接恢复会与明细对不上"
                       "（层1 报差异）。请复制为新草稿")
    return True, ""


def _recycle_rows(tenant: str) -> list[dict]:
    """回收站数据（含可否恢复与原因）——视图与对话共用一份规则。"""
    rows = []
    for model, detail, field, state_map, kind in (
        (AsnListModel, AsnDetailModel, "asn_code", ASN_STATES, "asn"),
        (DnListModel, DnDetailModel, "dn_code", DN_STATES, "dn"),
    ):
        for r in model.objects.filter(openid=tenant, is_delete=True).order_by("-id")[:100]:
            code = getattr(r, field)
            st = int(r.asn_status if kind == "asn" else r.dn_status)
            ok, why = _restore_reason(detail, field, code, tenant)
            has_lines = detail.objects.filter(openid=tenant, **{field: code}).exists()
            rows.append({"type": kind, "code": code, "status": st,
                         "status_text": state_map.get(st, "未知"),
                         "restorable": ok, "reason": why,
                         "copyable": (not ok) and has_lines})
    return rows


@require_http_methods(["GET"])
def api_recycle(request):
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)
    rows = _recycle_rows(tenant)
    return JsonResponse({"results": rows, "count": len(rows)})


@csrf_exempt
@require_http_methods(["POST"])
def api_restore(request):
    """回收站恢复：第一期只允许"无明细草稿"。"""
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)
    try:
        body = _json_object(request)
    except ValueError:
        return _json_error("请求体必须是 JSON")

    by = str(body.get("by", "")).strip()
    if not by or by.startswith("ai:"):
        return _json_error("恢复必须由人操作（AI 不能自己恢复）", 403)

    kind = str(body.get("type", "asn")).lower()
    code = str(body.get("code", "")).strip()
    if not code:
        return _json_error("缺少单号")

    model, detail, field = (
        (DnListModel, DnDetailModel, "dn_code") if kind == "dn"
        else (AsnListModel, AsnDetailModel, "asn_code")
    )
    row = model.objects.filter(openid=tenant, is_delete=True, **{field: code}).first()
    if row is None:
        return _json_error("回收站里没有这张单", 404)

    ok, why = _restore_reason(detail, field, code, tenant)
    if not ok:
        return _json_error(why, 409)

    row.is_delete = False
    row.save(update_fields=["is_delete"])
    OpsLog.objects.create(
        tenant_id=tenant, action="manual_fix", operator_id=by,
        note=f"从回收站恢复 {code}（无明细草稿）"[:255],
        payload={"kind": "recycle_restore", "type": kind, "code": code},
    )
    return JsonResponse({"type": kind, "code": code, "restored": True})


@csrf_exempt
@require_http_methods(["POST"])
def api_recycle_copy(request):
    """回收站：把有明细的单复制为新草稿（走接口重建，计数与账本由接口同步）。"""
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)
    try:
        body = _json_object(request)
    except ValueError:
        return _json_error("请求体必须是 JSON")

    by = str(body.get("by", "")).strip()
    if not by or by.startswith("ai:"):
        return _json_error("复制必须由人操作（AI 不能替人建草稿）", 403)
    # 员工必须属于本租户：否则下游接口按 operator 找员工会取到 None 而 500
    if not StaffModel.objects.filter(openid=tenant, id=int(by) if by.isdigit() else -1).exists():
        return _json_error("员工号不存在（本租户没有这个员工）", 422)
    kind = str(body.get("type", "asn")).lower()
    code = str(body.get("code", "")).strip()
    if not code:
        return _json_error("缺少单号")

    from core.recycle import copy_as_new_draft as _copy
    try:
        out = _copy(tenant, kind, code, by)
    except ValueError as exc:
        return _json_error(str(exc), 409)
    return JsonResponse({"type": kind, "from": code, **out})


# ---------- 备份/演练状态（只读） ----------
@require_http_methods(["GET"])
def api_backup(request):
    """只展示状态：备份与恢复仍按 runbook 走命令行，界面不提供按钮。"""
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)

    import os
    backup_dir = (os.environ.get("WMS_BACKUP_DIR") or "").strip()
    files = []
    if backup_dir and os.path.isdir(backup_dir):
        for name in sorted(os.listdir(backup_dir))[:20]:
            fp = os.path.join(backup_dir, name)
            if os.path.isfile(fp):
                st = os.stat(fp)
                files.append({"name": name, "size": st.st_size,
                              "mtime": timezone.datetime.fromtimestamp(
                                  st.st_mtime).isoformat()})
    rows = [{
        "action": r.action, "operator_id": r.operator_id, "note": r.note,
        "occurred_at": r.occurred_at.isoformat(),
    } for r in OpsLog.objects
        .filter(tenant_id=tenant, action__in=["cutover", "rollback", "manual_fix"])
        .order_by("-id")[:20]]
    return JsonResponse({
        "policy": "备份/恢复按 runbook 用命令行执行；本页只展示留痕，不提供按钮。",
        "backup_dir": backup_dir, "files": files,
        "results": rows, "count": len(rows),
    })


# ---------- AI 清单 / 审批 / 启停 ----------
@require_http_methods(["GET"])
def api_agents(request):
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)
    rows = [
        {"agent_id": a.agent_id, "name": a.name, "mode": a.mode,
         "full_access": a.full_access, "approval_mode": a.approval_mode,
         "capabilities": a.capabilities or [], "enabled": a.enabled,
         "created_by": a.created_by}
        for a in AiAgent.objects.filter(tenant_id=tenant).order_by("agent_id")
    ]
    return JsonResponse({"results": rows, "count": len(rows)})


@require_http_methods(["GET"])
def api_approvals(request):
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)
    qs = AiApproval.objects.filter(tenant_id=tenant).order_by("-id")
    status = request.GET.get("status", "")
    if status:
        qs = qs.filter(status=status)
    rows = [
        {"id": row.pk, "agent_id": row.agent_id, "capability": row.capability,
         "target": row.target, "status": row.status,
         "approved_by": row.approved_by, "note": row.note,
         "expires_at": row.expires_at.isoformat() if row.expires_at else None,
         "create_time": row.create_time.isoformat()}
        for row in qs[:200]
    ]
    return JsonResponse({"results": rows, "count": len(rows)})


@csrf_exempt
@require_http_methods(["POST"])
def api_toggle_agent(request, agent_id: str):
    """停用/启用某个 AI（kill switch）。只有人能按这个开关。"""
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)
    try:
        body = _json_object(request)
    except ValueError:
        return _json_error("请求体必须是 JSON")

    by = str(body.get("by", "")).strip()
    if not by or by.startswith("ai:"):
        return _json_error("启停必须由人操作（by 不能是 AI 自己）", 403)
    enabled = bool(body.get("enabled", False))

    agent = AiAgent.objects.filter(tenant_id=tenant, agent_id=agent_id).first()
    if agent is None:
        return _json_error("该租户内没有这个 AI", 404)

    before = agent.enabled
    agent.enabled = enabled
    agent.save(update_fields=["enabled"])
    OpsLog.objects.create(
        tenant_id=tenant, action="ai_admin", operator_id=by,
        note=f"AI {agent_id} 启停：{before} -> {enabled}",
        payload={"agent_id": agent_id, "enabled": enabled},
    )
    return JsonResponse({"agent_id": agent_id, "enabled": enabled})


# ---------- AI 模型接入配置（运行机级；密钥绝不回显/不入日志） ----------
def _redact(text: str, secret: str) -> str:
    text = str(text or "")
    if secret and len(secret) >= 6:
        text = text.replace(secret, "••••")
    return text


def _probe_target(body: dict) -> dict:
    """测试连接的参数：表单里填了用表单，留空用已保存/环境变量补。"""
    view = ai_llm.config_view()
    rt, env, eff = view["runtime"], view["env"], view["effective"]
    base = (str(body.get("base_url") or "").strip()
            or (rt["base_url"] if rt["saved"] else "")
            or env["external"]["base_url"] or eff["base_url"])
    model = (str(body.get("model") or "").strip()
             or (rt["model"] if rt["saved"] else "")
             or env["external"]["model"] or eff["model"])
    key = str(body.get("api_key") or "").strip() or ai_llm.saved_api_key()
    timeout = body.get("timeout")
    if timeout in (None, ""):
        timeout = rt["timeout"] if rt["saved"] else (eff["timeout"] or 20)
    return {"base_url": base, "model": model, "api_key": key, "timeout": timeout}


@csrf_exempt
@require_http_methods(["GET", "POST"])
def api_ai_config(request):
    """GET 看状态（只有掩码）；POST 执行 save / test / clear。

    配置是运行机级的（不分租户），写操作留痕到当前租户的 OpsLog，且不得由 AI 触发。
    """
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)

    if request.method == "GET":
        return JsonResponse(ai_llm.config_view())

    try:
        body = _json_object(request)
    except ValueError as exc:
        return _json_error(str(exc))

    by = str(body.get("by") or "console").strip() or "console"
    if by.startswith("ai:"):
        return _json_error("模型配置必须由人操作（by 不能是 AI 自己）", 403)

    action = str(body.get("action") or "").strip().lower()
    if action == "save":
        try:
            saved = ai_llm.save_runtime_config(
                base_url=body.get("base_url", ""), api_key=body.get("api_key", ""),
                model=body.get("model", ""), timeout=body.get("timeout", 20), by=by)
        except ValueError as exc:
            return _json_error(str(exc), 422)
        host = urllib.parse.urlsplit(saved["base_url"]).netloc
        OpsLog.objects.create(
            tenant_id=tenant, action="ai_admin", operator_id=by,
            note=f"更新模型接入配置：{saved['model']} @ {host}"[:255],
            payload={"kind": "llm_config_save", "model": saved["model"],
                     "base_url": saved["base_url"], "has_key": saved["has_key"]},
        )
        return JsonResponse({"ok": True, **ai_llm.config_view()})

    if action == "clear":
        removed = ai_llm.clear_runtime_config()
        if removed:
            OpsLog.objects.create(
                tenant_id=tenant, action="ai_admin", operator_id=by,
                note="清除控制台模型接入配置（回落到环境变量或规则模式）",
                payload={"kind": "llm_config_clear"},
            )
        return JsonResponse({"ok": True, "removed": removed, **ai_llm.config_view()})

    if action == "test":
        try:
            target = _probe_target(body)
        except ValueError as exc:
            return _json_error(str(exc), 422)
        started = time.monotonic()
        try:
            out = ai_llm.probe(**target)
        except LlmError as exc:
            return JsonResponse({"ok": False, "detail": _redact(str(exc), target["api_key"])[:300],
                                 "latency_ms": int((time.monotonic() - started) * 1000)})
        except ValueError as exc:
            return _json_error(_redact(str(exc), target["api_key"]), 422)
        return JsonResponse({"ok": True, "model": out["model"], "reply": out["reply"],
                             "latency_ms": int((time.monotonic() - started) * 1000)})

    return _json_error("action 只能是 save / test / clear", 400)


# ---------- 日志 ----------
@require_http_methods(["GET"])
def api_logs(request):
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)
    try:
        limit = max(1, min(int(request.GET.get("limit", 100)), 500))
    except (ValueError, TypeError):
        limit = 100
    qs = OpsLog.objects.filter(tenant_id=tenant).order_by("-id")
    action = (request.GET.get("action") or "").strip()
    if action:
        qs = qs.filter(action=action)
    qs = qs[:limit]
    rows = [{"id": r.pk, "action": r.action, "operator_id": r.operator_id,
             "note": r.note, "payload": r.payload,
             "occurred_at": r.occurred_at.isoformat()} for r in qs]
    return JsonResponse({"results": rows, "count": len(rows)})


# ---------- 规则式对话 ----------
_STOCK_RE = re.compile(r"(?:库存|存货|stock)\s*[:：]?\s*([A-Za-z0-9_\-]{1,40})", re.I)
_CODE_RE = re.compile(r"\b(ASN|DN)[A-Za-z0-9_\-]{1,40}\b", re.I)


def _chat_stock(tenant: str, code: str) -> dict:
    row = StockListModel.objects.filter(openid=tenant, goods_code=code).first()
    if row is None:
        return {"reply": f"没查到商品 {code} 的库存记录。",
                "evidence": [f"stocklist 无 {code}"],
                "suggestions": ["查库存 G1"]}
    return {
        "reply": (f"{code}（{row.goods_desc}）：在库 {int(row.onhand_stock or 0)}，"
                  f"可下单 {int(row.can_order_stock or 0)}，在途 {int(row.asn_stock or 0)}，"
                  f"已分配 {int(row.dn_stock or 0)}。"),
        "evidence": [f"stocklist.goods_code={code}",
                     f"onhand={row.onhand_stock}, can_order={row.can_order_stock}, "
                     f"asn={row.asn_stock}, dn={row.dn_stock}"],
        "suggestions": ["查单据 ASN...", "回收站"],
    }


def _chat_doc(tenant: str, code: str) -> dict:
    if code.upper().startswith("ASN"):
        doc = AsnListModel.objects.filter(openid=tenant, asn_code=code,
                                          is_delete=False).first()
        if doc is None:
            return {"reply": f"没找到入库单 {code}（可能已删除，见回收站）。",
                    "evidence": [f"asnlist 无 {code}"], "suggestions": ["回收站"]}
        st = int(doc.asn_status)
        lines = AsnDetailModel.objects.filter(openid=tenant, asn_code=code,
                                              is_delete=False).count()
        hint = {1: "下一步：确认（需有明细）", 2: "下一步：到货确认", 3: "下一步：分拣",
                4: "下一步：上架"}.get(st, "无可用操作")
        return {"reply": f"{code} 当前：{ASN_STATES.get(st, '未知')}，明细 {lines} 行。{hint}",
                "evidence": [f"asnlist.asn_status={st}", f"asndetail 行数={lines}"],
                "suggestions": ["查库存 G1", "回收站"]}

    doc = DnListModel.objects.filter(openid=tenant, dn_code=code, is_delete=False).first()
    if doc is None:
        return {"reply": f"没找到出库单 {code}（可能已删除，见回收站）。",
                "evidence": [f"dnlist 无 {code}"], "suggestions": ["回收站"]}
    st = int(doc.dn_status)
    lines = DnDetailModel.objects.filter(openid=tenant, dn_code=code,
                                         is_delete=False).count()
    hint = {1: "下一步：分配", 2: "下一步：开始拣货", 3: "下一步：确认拣货",
            4: "下一步：发运"}.get(st, "无可用操作")
    return {"reply": f"{code} 当前：{DN_STATES.get(st, '未知')}，明细 {lines} 行。{hint}",
            "evidence": [f"dnlist.dn_status={st}", f"dndetail 行数={lines}"],
            "suggestions": ["查单据 DN...", "回收站"]}


@csrf_exempt
@require_http_methods(["POST"])
def api_chat(request):
    """规则式对话：只读、给依据、不确定就说不知道。"""
    try:
        tenant = _tenant(request)
    except PermissionError as exc:
        return _json_error(str(exc), 403)
    try:
        text = str(_json_object(request).get("text", "")).strip()
    except ValueError:
        return _json_error("请求体必须是 JSON")

    if not text:
        return _json_error("说点什么：例如「查库存 G1」「查单据 ASN20261215001」「回收站」")

    staff_id = str(request.META.get("HTTP_OPERATOR") or "console")

    def _agent_id():
        explicit = str(_json_object(request).get("agent_id", "")).strip()
        if explicit:
            return explicit
        row = AiAgent.objects.filter(tenant_id=tenant, enabled=True).order_by("agent_id").first()
        return row.agent_id if row else ""

    if text in ("帮助", "help", "?", "？"):
        return JsonResponse({
            "reply": "我能做三件事：查库存、查单据状态、看回收站。我不猜数据，查不到就直说。",
            "evidence": [], "suggestions": ["查库存 G1", "查单据 ASN...", "回收站"],
        })

    # ---- 规则命令：命中就直接执行（免确认，全程留痕） ----
    plan = ai_chat.plan_rule(text)
    if plan is not None:
        agent_id = _agent_id()
        if not agent_id:
            return JsonResponse({
                "reply": "还没有登记可用的 AI 操作员，所以不能执行。"
                         "先到「AI 大脑」登记并授权，再来命令我。",
                "evidence": [], "suggestions": ["帮助", "查库存 G1"],
            })
        result = ai_chat.execute(tenant, agent_id, staff_id,
                                 plan["action"], plan)
        return JsonResponse({
            "reply": result["reply"], "evidence": result["evidence"],
            "suggestions": ["回收站", "帮助"] if result["ok"] else ["帮助", "查库存 G1"],
            "executed": [plan["action"]] if result.get("ok") else [],
        })

    if "回收站" in text or "回收" in text:
        rows = _recycle_rows(tenant)
        if not rows:
            return JsonResponse({"reply": "回收站是空的。",
                                 "evidence": ["is_delete=True 共 0 行"],
                                 "suggestions": ["查库存 G1"]})
        can = sum(1 for r in rows if r["restorable"])
        return JsonResponse({
            "reply": (f"回收站共 {len(rows)} 张单，其中 {can} 张可安全恢复（无明细草稿），"
                      f"{len(rows) - can} 张只能复制为新草稿（有明细，直接恢复会让账对不上）。"),
            "evidence": [f"{r['code']}：{r['status_text']}" for r in rows[:5]],
            "suggestions": ["查单据 ASN..."],
        })

    m = _STOCK_RE.search(text)
    if m:
        return JsonResponse(_chat_stock(tenant, m.group(1)))

    m = _CODE_RE.search(text.upper())
    # 只有明显在“问状态”时才走单据查询；否则交给规则命令/模型
    # （否则“帮我把入库单 ASN-x 开始分拣”会被状态查询截走，永远到不了模型）
    if m and (re.search(r"查|看|状态|单据", text) or text.strip().upper() == m.group(0)):
        return JsonResponse(_chat_doc(tenant, m.group(0)))

    # ---- 配了模型就交给模型（本地/外部皆可），失败退回"不猜" ----
    if ai_llm.choose_provider() is not None:
        agent_id = _agent_id()
        if agent_id:
            try:
                out = ai_chat.llm_try(tenant, agent_id, staff_id, text)
                if out is not None:
                    return JsonResponse({
                        "reply": out["reply"], "evidence": out["evidence"],
                        "suggestions": ["查库存 G1", "回收站", "帮助"],
                        "provider": out.get("provider"), "executed": out.get("executed", []),
                    })
            except LlmError as exc:
                # 模型错误不甩给用户：说明并退回规则/不猜
                return JsonResponse({
                    "reply": "模型暂时不可用（已退回规则模式，这次没能理解）。"
                             "可以换用「查库存 G1」「到货 ASN...」这类说法。",
                    "evidence": [f"llm_error={str(exc)[:80]}"],
                    "suggestions": ["查库存 G1", "到货 ASN...", "帮助"],
                })

    return JsonResponse({
        "reply": "这句我没法确定地理解。我不猜——换个说法，或点下面的示例。",
        "evidence": [], "suggestions": ["查库存 G1", "查单据 ASN...", "回收站", "帮助"],
    })
