"""对话大脑：既能回答，也能**下命令执行**（用户要求：免确认、全程留痕）。

## 两条路

1. **规则命令**（永远可用，离线可测）：`到货 ASN-x`、`开始分拣 ASN-x`、`建商品 G9 垫片`。
2. **大模型**（配了 provider 才走）：把用户那句话 + 少量工具定义交给模型，
   由它决定调用哪个工具；工具执行走**同一个 AiOperator（同一套接口）**，
   执行记录写 OpsLog（`ai_action`）。

模型不可用 / 返回看不懂 → 自动退回规则，不把错误甩给用户；
回复里注明用了哪个 provider，便于判断"这句话是谁理解的"。

## 数据最小化

发给模型的只有：用户这句话 + 工具名/参数说明 + 已找到的单号/商品码这类必要片段。
不送整表、不送供应商/客户名称。
"""

from __future__ import annotations

import json
import re

from core.ai import llm
from core.ai.inproc import InProcessHttp
from core.ai.operator import AiOperator
from core.ai.policy import AiDenied
from asn.models import AsnListModel
from dn.models import DnDetailModel, DnListModel, PickingListModel
from stock.models import StockBinModel

__all__ = ["plan_rule", "execute", "llm_try", "TOOLS"]

_RE_RECEIVE = re.compile(r"^(?:到货|确认到货|收货)\s*[:：]?\s*(ASN[\w-]+)", re.I)
_RE_PRESORT = re.compile(r"^(?:开始分拣|分拣)\s*[:：]?\s*(ASN[\w-]+)", re.I)
_RE_ALLOC = re.compile(r"^(?:分配出库单|分配)\s*[:：]?\s*(DN[\w-]+)", re.I)
_RE_PICK = re.compile(r"^(?:确认拣货|拣货完成)\s*[:：]?\s*(DN[\w-]+)", re.I)
_RE_DISPATCH = re.compile(r"^(?:发运|发货)\s*[:：]?\s*(DN[\w-]+)\s+(\S+)", re.I)
_RE_CUST = re.compile(r"^(?:建客户|新建客户|新增客户)\s+(\S+)$")
_RE_SUP = re.compile(r"^(?:建供应商|新建供应商|新增供应商)\s+(\S+)$")
_RE_DN_NEW = re.compile(r"^(?:建出库单|开出库单|新建出库单)\s+(DN[\w-]+)\s+(\S+)$", re.I)
_RE_DN_LINE = re.compile(r"^(?:加出库明细|出库明细)\s+(DN[\w-]+)\s+(\S+)\s+(\d+)$", re.I)
_RE_MOVE = re.compile(r"^(?:移库)\s+(\S+)\s+(\S+)\s+(\S+)\s+(\d+)$")
_RE_POD = re.compile(r"^(?:签收|签收出库单)\s+(DN[\w-]+)$", re.I)
_RE_ALLOC_ALL = re.compile(r"^(?:批量分配|批量分配出库单)$")
_RE_STAFF = re.compile(r"^(?:建员工|新建员工|新增员工)\s+(\S+)(?:\s+(\S+))?$")
_RE_ADJUST = re.compile(r"^(?:盘点调整|调账)\s+(\S+)\s+(\S+)\s+(\d+)\s+(.+)$")
_RE_CANCEL = re.compile(r"^(?:取消出库单|取消)\s+(DN[\w-]+)(?:\s+(.+))?$", re.I)
_RE_WH = re.compile(r"^(?:建仓库|新建仓库|新增仓库)\s+(\S+)$")
_RE_BIN = re.compile(r"^(?:建库位|新建库位|新增库位)\s+(\S+)$")
_RE_SETTLE = re.compile(r"^(?:分拣结算|结算分拣)\s*[:：]?\s*(ASN[\w-]+)$", re.I)
_RE_PUTAWAY = re.compile(r"^(?:上架|上架入库)\s*[:：]?\s*(ASN[\w-]+)\s+(\S+)$", re.I)
_RE_GOODS = re.compile(r"^(?:建商品|新建商品|新增商品|添加商品)\s+(\S+)\s+(\S+)(?:\s+(\S+))?$")


def plan_rule(text: str) -> dict | None:
    """把一句中文命令解析成动作；解析不了返回 None（交给问答或说不懂）。"""
    text = text.strip()
    m = _RE_RECEIVE.match(text)
    if m:
        return {"action": "asn.receive", "doc": m.group(1)}
    m = _RE_PRESORT.match(text)
    if m:
        return {"action": "asn.start_sorting", "doc": m.group(1)}
    m = _RE_SETTLE.match(text)
    if m:
        return {"action": "asn.sort_settle", "doc": m.group(1)}
    m = _RE_PUTAWAY.match(text)
    if m:
        return {"action": "asn.putaway", "doc": m.group(1), "bin": m.group(2)}
    m = _RE_POD.match(text)
    if m:
        return {"action": "dn.pod", "doc": m.group(1)}
    m = _RE_ALLOC_ALL.match(text)
    if m:
        return {"action": "dn.allocate_all"}
    m = _RE_STAFF.match(text)
    if m:
        return {"action": "staff.create", "staff_name": m.group(1),
                "staff_type": (m.group(2) or "").strip()}
    m = _RE_CANCEL.match(text)
    if m:
        return {"action": "dn.cancel", "doc": m.group(1),
                "reason": (m.group(2) or "").strip()}
    m = _RE_WH.match(text)
    if m:
        return {"action": "warehouse.create", "warehouse_name": m.group(1)}
    m = _RE_BIN.match(text)
    if m:
        return {"action": "bin.create", "bin_name": m.group(1)}
    m = _RE_ADJUST.match(text)
    if m:
        return {"action": "stock.adjust", "goods_code": m.group(1), "bin": m.group(2),
                "actual_qty": int(m.group(3)), "reason": m.group(4).strip()}
    m = _RE_CUST.match(text)
    if m:
        return {"action": "customer.create", "customer_name": m.group(1)}
    m = _RE_SUP.match(text)
    if m:
        return {"action": "supplier.create", "supplier_name": m.group(1)}
    m = _RE_DN_NEW.match(text)
    if m:
        return {"action": "dn.create", "dn_code": m.group(1), "customer": m.group(2)}
    m = _RE_DN_LINE.match(text)
    if m:
        return {"action": "dn.add_line", "dn_code": m.group(1),
                "goods_code": m.group(2), "qty": int(m.group(3))}
    m = _RE_MOVE.match(text)
    if m:
        return {"action": "stock.move", "goods_code": m.group(1), "from_bin": m.group(2),
                "to_bin": m.group(3), "qty": int(m.group(4))}
    m = _RE_ALLOC.match(text)
    if m:
        return {"action": "dn.allocate", "doc": m.group(1)}
    m = _RE_PICK.match(text)
    if m:
        return {"action": "dn.pick", "doc": m.group(1)}
    m = _RE_DISPATCH.match(text)
    if m:
        return {"action": "dn.dispatch", "doc": m.group(1), "driver": m.group(2)}
    m = _RE_GOODS.match(text)
    if m:
        return {"action": "goods.create",
                "goods_code": m.group(1), "goods_desc": m.group(2).strip(),
                "goods_supplier": (m.group(3) or "").strip()}
    return None


def _operator(tenant: str, agent_id: str, staff_id, client) -> AiOperator:
    return AiOperator(client=client or InProcessHttp(tenant, staff_id),
                      tenant_id=tenant, agent_id=agent_id, staff_id=staff_id)


def execute(tenant: str, agent_id: str, staff_id, action: str, args: dict,
            client=None) -> dict:
    """执行一个动作；返回给对话用的结果（含证据）。失败也返回可读原因。"""
    ai = _operator(tenant, agent_id, staff_id, client)
    try:
        if action in ("asn.receive", "asn.start_sorting"):
            doc_no = str(args.get("doc", "")).strip()
            doc = AsnListModel.objects.filter(openid=tenant, asn_code=doc_no,
                                              is_delete=False).first()
            if doc is None:
                return {"ok": False, "action": action,
                        "reply": f"没找到入库单 {doc_no}（可能单号不对，或已删除）。",
                        "evidence": [f"asnlist 无 {doc_no}"]}
            if action == "asn.receive":
                ai.receive(doc_no=doc_no, pk=doc.pk)
                verb = "到货确认"
            else:
                ai.start_sorting(doc_no=doc_no, pk=doc.pk)
                verb = "开始分拣"
            doc.refresh_from_db()
            return {"ok": True, "action": action,
                    "reply": (f"已完成{verb}：{doc_no}，当前状态 "
                              f"{int(doc.asn_status)}。已记入 AI 操作留痕。"),
                    "evidence": [f"operator=ai:{agent_id}", f"{action} {doc_no}"]}

        if action in ("asn.sort_settle", "asn.putaway"):
            doc_no = str(args.get("doc", "")).strip()
            doc = AsnListModel.objects.filter(openid=tenant, asn_code=doc_no,
                                              is_delete=False).first()
            if doc is None:
                return {"ok": False, "action": action,
                        "reply": f"没找到入库单 {doc_no}。", "evidence": [f"asnlist 无 {doc_no}"]}
            from asn.models import AsnDetailModel as _AD
            lines = list(_AD.objects.filter(openid=tenant, asn_code=doc_no, is_delete=False))
            if not lines:
                return {"ok": False, "action": action,
                        "reply": f"{doc_no} 没有明细。", "evidence": ["asndetail 0 行"]}

            if action == "asn.sort_settle":
                goods_data = [{"goods_code": x.goods_code,
                               "goods_actual_qty": int(x.goods_qty or 0)} for x in lines]
                ai.settle_sorting(doc_no, {"asn_code": doc_no, "supplier": doc.supplier,
                                           "goodsData": goods_data})
                doc.refresh_from_db()
                return {"ok": True, "action": action,
                        "reply": (f"已分拣结算：{doc_no}（{len(goods_data)} 行，按明细数量），"
                                  f"当前状态 {int(doc.asn_status)}。已记入 AI 操作留痕。"),
                        "evidence": [f"operator=ai:{agent_id}", f"asn.sort_settle {doc_no}"]}

            bin_name = str(args.get("bin", "")).strip()
            if not bin_name:
                return {"ok": False, "action": action,
                        "reply": f"上架需要库位：例 上架 {doc_no} A-01", "evidence": []}
            res_data = [{"goods_code": x.goods_code, "qty": int(x.goods_qty or 0)}
                        for x in lines]
            ai.putaway(doc_no, {"asn_code": doc_no, "bin_name": bin_name,
                                "res_data": res_data})
            doc.refresh_from_db()
            return {"ok": True, "action": action,
                    "reply": (f"已上架：{doc_no} → {bin_name}（{len(res_data)} 行），"
                              f"当前状态 {int(doc.asn_status)}。已记入 AI 操作留痕。"),
                    "evidence": [f"operator=ai:{agent_id}",
                                 f"asn.putaway {doc_no} -> {bin_name}"]}

        if action == "dn.pod":
            doc_no = str(args.get("doc", "")).strip()
            doc = DnListModel.objects.filter(openid=tenant, dn_code=doc_no,
                                             is_delete=False).first()
            if doc is None:
                return {"ok": False, "action": action,
                        "reply": f"没找到出库单 {doc_no}。", "evidence": [f"dnlist 无 {doc_no}"]}
            lines = list(DnDetailModel.objects.filter(openid=tenant, dn_code=doc_no,
                                                      dn_status=5, is_delete=False))
            if not lines:
                return {"ok": False, "action": action,
                        "reply": f"{doc_no} 没有待签收的明细（只有已发运的单可以签收）。",
                        "evidence": ["dndetail dn_status=5 共 0 行"]}
            goods_data = [{"goods_code": d.goods_code,
                           "delivery_actual_qty": int(d.goods_qty or 0),
                           "delivery_damage_qty": 0} for d in lines]
            ai.confirm_pod(doc_no, doc.pk, goods_data)
            doc.refresh_from_db()
            return {"ok": True, "action": action,
                    "reply": f"已签收：{doc_no}（{len(goods_data)} 行，按明细数量全收），"
                             f"当前状态 {int(doc.dn_status)}。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"dn.pod {doc_no}"]}

        if action == "dn.allocate_all":
            # 新预订单(1，且有明细)先自动下达(1->2)——与单张「分配出库单」一致，
            # 否则批量分配永远只看到状态 2，新单用不了（PG 并发实测暴露）。
            released = 0
            for d in DnListModel.objects.filter(openid=tenant, dn_status=1, is_delete=False).order_by("id"):
                if not DnDetailModel.objects.filter(openid=tenant, dn_code=d.dn_code,
                                                    dn_status=1, is_delete=False).exists():
                    continue
                try:
                    ai.release_dn(d.dn_code, d.pk)
                    released += 1
                except Exception:  # noqa: BLE001 - 单张下达失败就留给批量分配结果里体现
                    continue
            ai.allocate_all_dn()
            pending = DnListModel.objects.filter(openid=tenant, dn_status=2, is_delete=False).count()
            pre = f"（其中 {released} 张预订单已自动下达）" if released else ""
            return {"ok": True, "action": action,
                    "reply": f"已批量分配所有待分配（状态 2）的出库单{pre}；当前还剩 {pending} 张状态 2。",
                    "evidence": [f"operator=ai:{agent_id}", "POST /dn/orderrelease/"]}

        if action == "staff.create":
            name = str(args.get("staff_name", "")).strip()
            if not name:
                return {"ok": False, "action": action, "reply": "建员工需要姓名：例 建员工 李四",
                        "evidence": []}
            stype = str(args.get("staff_type", "")).strip() or "普通"
            ai.create_staff({"staff_name": name, "staff_type": stype})
            return {"ok": True, "action": action,
                    "reply": f"已新建员工：{name}（{stype}）。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"POST /staff/ {name}"]}

        if action == "dn.cancel":
            doc_no = str(args.get("doc", "")).strip()
            doc = DnListModel.objects.filter(openid=tenant, dn_code=doc_no,
                                             is_delete=False).first()
            if doc is None:
                return {"ok": False, "action": action,
                        "reply": f"没找到出库单 {doc_no}。", "evidence": [f"dnlist 无 {doc_no}"]}
            ai.cancel_dn(doc_no, doc.pk, str(args.get("reason", "")))
            doc.refresh_from_db()
            return {"ok": True, "action": action,
                    "reply": f"已取消出库单：{doc_no}（当前状态 {int(doc.dn_status)}）。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"dn.cancel {doc_no}"]}

        if action == "warehouse.create":
            name = str(args.get("warehouse_name", "")).strip()
            if not name:
                return {"ok": False, "action": action, "reply": "建仓库需要名称：例 建仓库 二号仓",
                        "evidence": []}
            ai.create_warehouse({"warehouse_name": name})
            return {"ok": True, "action": action,
                    "reply": f"已新建仓库：{name}。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"POST /warehouse/ {name}"]}

        if action == "bin.create":
            name = str(args.get("bin_name", "")).strip()
            if not name:
                return {"ok": False, "action": action, "reply": "建库位需要名称：例 建库位 C-01",
                        "evidence": []}
            from binsize.models import ListModel as BinSize
            from binproperty.models import ListModel as BinProperty
            size = str(args.get("bin_size", "")).strip() or (
                BinSize.objects.filter(openid=tenant).values_list("bin_size", flat=True).first() or "")
            prop = str(args.get("bin_property", "")).strip() or (
                BinProperty.objects.filter(openid=tenant)
                .values_list("bin_property", flat=True).first() or "")
            if not size or not prop:
                return {"ok": False, "action": action,
                        "reply": "这个租户还缺库位尺寸或属性字典，先在系统里建好，再让我建库位。",
                        "evidence": [f"bin_size={size or '-'} bin_property={prop or '-'}"]}
            ai.create_bin({"bin_name": name, "bin_size": size, "bin_property": prop})
            return {"ok": True, "action": action,
                    "reply": f"已新建库位：{name}（尺寸 {size}，属性 {prop}）。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"POST /binset/ {name}"]}

        if action == "stock.adjust":
            bin_name = str(args.get("bin", "")).strip()
            gcode = str(args.get("goods_code", "")).strip()
            try:
                actual = int(args.get("actual_qty"))
            except (TypeError, ValueError):
                return {"ok": False, "action": action, "reply": "实盘数量必须是整数。", "evidence": []}
            reason = str(args.get("reason", "")).strip()
            if not (bin_name and gcode and reason):
                return {"ok": False, "action": action,
                        "reply": "盘点调整需要：商品 库位 实盘数 原因。例 盘点调整 G1 A-01 8 破损未登记",
                        "evidence": []}
            res = ai.adjust_stock(bin_name=bin_name, goods_code=gcode, actual_qty=actual,
                                  reason=reason)
            before = res.get("before") if isinstance(res, dict) else "?"
            diff = res.get("diff") if isinstance(res, dict) else "?"
            return {"ok": True, "action": action,
                    "reply": (f"已调账：{bin_name} 的 {gcode} 账面 {before} → {actual}"
                              f"（差 {diff:+}）。原因：{reason}。已记入 AI 操作留痕。" if isinstance(diff, int)
                              else f"已调账：{bin_name} 的 {gcode} → {actual}。已记入 AI 操作留痕。"),
                    "evidence": [f"operator=ai:{agent_id}",
                                 f"inventory.adjust {bin_name}/{gcode} {before}->{actual}"]}

        if action == "customer.create":
            name = str(args.get("customer_name", "")).strip()
            if not name:
                return {"ok": False, "action": action, "reply": "建客户需要名称：例 建客户 华东客户",
                        "evidence": []}
            ai.create_customer({"customer_name": name})
            return {"ok": True, "action": action,
                    "reply": f"已新建客户：{name}。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"POST /customer/ {name}"]}

        if action == "supplier.create":
            name = str(args.get("supplier_name", "")).strip()
            if not name:
                return {"ok": False, "action": action, "reply": "建供应商需要名称：例 建供应商 S2",
                        "evidence": []}
            ai.create_supplier({"supplier_name": name})
            return {"ok": True, "action": action,
                    "reply": f"已新建供应商：{name}。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"POST /supplier/ {name}"]}

        if action == "dn.create":
            code = str(args.get("dn_code", "")).strip()
            cust = str(args.get("customer", "")).strip()
            if not code or not cust:
                return {"ok": False, "action": action,
                        "reply": "建出库单需要：单号 和 客户。例 建出库单 DN1001 C1", "evidence": []}
            try:
                created = ai.create_dn({"dn_code": code, "customer": cust,
                                        "creater": str(staff_id)}, custom_code=code)
            except AiDenied:
                raise
            real = (created or {}).get("dn_code") if isinstance(created, dict) else code
            return {"ok": True, "action": action,
                    "reply": f"已新建出库单：{real}（客户 {cust}）。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"POST /dn/list/ {real}"]}

        if action == "dn.add_line":
            doc_no = str(args.get("dn_code", "")).strip()
            gcode = str(args.get("goods_code", "")).strip()
            qty = int(args.get("qty") or 0)
            doc = DnListModel.objects.filter(openid=tenant, dn_code=doc_no,
                                             is_delete=False).first()
            if doc is None:
                return {"ok": False, "action": action,
                        "reply": f"没找到出库单 {doc_no}。", "evidence": [f"dnlist 无 {doc_no}"]}
            if qty <= 0:
                return {"ok": False, "action": action, "reply": "数量要大于 0。", "evidence": []}
            ai.add_dn_lines({"dn_code": doc_no, "customer": doc.customer,
                             "goods_code": [gcode], "goods_qty": [qty]})
            return {"ok": True, "action": action,
                    "reply": f"已为 {doc_no} 加上明细：{gcode} × {qty}。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"POST /dn/detail/ {doc_no}/{gcode}={qty}"]}

        if action == "stock.move":
            gcode = str(args.get("goods_code", "")).strip()
            frm = str(args.get("from_bin", "")).strip()
            to = str(args.get("to_bin", "")).strip()
            qty = int(args.get("qty") or 0)
            row = StockBinModel.objects.filter(openid=tenant, goods_code=gcode,
                                               bin_name=frm).order_by("id").first()
            if row is None:
                return {"ok": False, "action": action,
                        "reply": f"没找到库位明细：{gcode} @ {frm}。",
                        "evidence": [f"stockbin 无 {gcode}/{frm}"]}
            if qty <= 0:
                return {"ok": False, "action": action, "reply": "数量要大于 0。", "evidence": []}
            ai.move_bin(row.pk, gcode, frm, to, qty)
            return {"ok": True, "action": action,
                    "reply": f"已移库：{gcode} {qty} 件，{frm} → {to}。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"stock.move {frm}->{to} {gcode}={qty}"]}

        if action in ("dn.allocate", "dn.pick", "dn.dispatch"):
            doc_no = str(args.get("doc", "")).strip()
            doc = DnListModel.objects.filter(openid=tenant, dn_code=doc_no,
                                             is_delete=False).first()
            if doc is None:
                return {"ok": False, "action": action,
                        "reply": f"没找到出库单 {doc_no}（可能单号不对，或已删除）。",
                        "evidence": [f"dnlist 无 {doc_no}"]}

            if action == "dn.allocate":
                released = False
                if int(doc.dn_status) == 1:
                    ai.release_dn(doc_no, doc.pk)   # 预订单先下达(1->2)，才能分配
                    released = True
                    doc.refresh_from_db()
                ai.allocate_dn(doc_no, doc.pk)
                doc.refresh_from_db()
                verb = "已下达并分配" if released else "已分配"
                return {"ok": True, "action": action,
                        "reply": (f"{verb}出库单：{doc_no}，当前状态 {int(doc.dn_status)}（拣货中）。"
                                  f"已记入 AI 操作留痕。"),
                        "evidence": [f"operator=ai:{agent_id}",
                                     f"dn.allocate {doc_no}" + (" (release+allocate)" if released else "")]}

            if action == "dn.pick":
                tasks = list(PickingListModel.objects.filter(
                    openid=tenant, dn_code=doc_no, picking_status=0))
                if not tasks:
                    return {"ok": False, "action": action,
                            "reply": f"{doc_no} 没有待拣的拣货任务（先分配，或已拣完）。",
                            "evidence": ["pickinglist 待拣 0 行"]}
                goods_data = [{"goods_code": t.goods_code, "bin_name": t.bin_name,
                               "t_code": t.t_code, "pick_qty": int(t.pick_qty or 0)}
                              for t in tasks]
                ai.confirm_pick(doc_no, doc.pk, goods_data)
                doc.refresh_from_db()
                return {"ok": True, "action": action,
                        "reply": (f"已确认拣货：{doc_no}（{len(goods_data)} 行），"
                                  f"当前状态 {int(doc.dn_status)}。已记入 AI 操作留痕。"),
                        "evidence": [f"operator=ai:{agent_id}",
                                     f"dn.pick {doc_no} 行数={len(goods_data)}"]}

            driver = str(args.get("driver", "")).strip()
            if not driver:
                return {"ok": False, "action": action,
                        "reply": f"发运 {doc_no} 需要司机名：例 发运 {doc_no} 张三",
                        "evidence": []}
            ai.dispatch_dn(doc_no, doc.pk, driver)
            doc.refresh_from_db()
            return {"ok": True, "action": action,
                    "reply": f"已发运：{doc_no}，当前状态 {int(doc.dn_status)}。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"dn.dispatch {doc_no} driver={driver}"]}

        if action == "goods.create":
            code = str(args.get("goods_code", "")).strip()
            desc = str(args.get("goods_desc", "")).strip()
            if not code or not desc:
                return {"ok": False, "action": action,
                        "reply": "建商品需要：商品编码 和 名称（供应商必填）。例：建商品 G9 垫片 S1",
                        "evidence": []}
            payload = {"goods_code": code, "goods_desc": desc,
                       "goods_supplier": str(args.get("goods_supplier", "")).strip()}
            # 接口要求这些字典值都已存在；用该租户现有的第一个值（真实数据，不编造）
            for app, field in (("goodsunit", "goods_unit"), ("goodsclass", "goods_class"),
                               ("goodsbrand", "goods_brand"), ("goodscolor", "goods_color"),
                               ("goodsshape", "goods_shape"), ("goodsspecs", "goods_specs"),
                               ("goodsorigin", "goods_origin")):
                mod = __import__(f"{app}.models", fromlist=["ListModel"])
                val = str(args.get(field, "")).strip() or (
                    mod.ListModel.objects.filter(openid=tenant)
                    .values_list(field, flat=True).first() or "")
                payload[field] = val
            missing = [k for k in ("goods_unit", "goods_class", "goods_brand", "goods_color",
                                   "goods_shape", "goods_specs", "goods_origin")
                       if not payload.get(k)]
            if missing:
                return {"ok": False, "action": action,
                        "reply": "这个租户还缺商品字典（单位/分类/品牌/颜色/形状/规格/产地），"
                                 "先在系统里建好，再让我建商品。",
                        "evidence": [f"missing={','.join(missing)}"]}
            ai.create_goods(payload)
            return {"ok": True, "action": action,
                    "reply": f"已新建商品：{code}（{desc}）。已记入 AI 操作留痕。",
                    "evidence": [f"operator=ai:{agent_id}", f"POST /goods/ {code}"]}

        return {"ok": False, "action": action, "reply": f"不认识的动作：{action}",
                "evidence": []}
    except AiDenied as exc:
        return {"ok": False, "action": action,
                "reply": f"没做成：{exc.message}（{exc.code}）",
                "evidence": [f"denied={exc.code}"]}


# ---------- 大模型工具调用 ----------
TOOLS = [
    {"type": "function", "function": {
        "name": "asn_receive", "description": "对入库单做到货确认",
        "parameters": {"type": "object", "properties": {
            "doc": {"type": "string", "description": "入库单号，如 ASN20261215001"}},
            "required": ["doc"]}}},
    {"type": "function", "function": {
        "name": "asn_start_sorting", "description": "对已到货入库单开始分拣",
        "parameters": {"type": "object", "properties": {
            "doc": {"type": "string", "description": "入库单号"}},
            "required": ["doc"]}}},
    {"type": "function", "function": {
        "name": "goods_create", "description": "新建商品（主数据）",
        "parameters": {"type": "object", "properties": {
            "goods_code": {"type": "string"}, "goods_desc": {"type": "string"}},
            "required": ["goods_code", "goods_desc"]}}},
    {"type": "function", "function": {
        "name": "dn_allocate", "description": "分配出库单并生成拣货任务",
        "parameters": {"type": "object", "properties": {
            "doc": {"type": "string", "description": "出库单号，如 DN20261215001"}},
            "required": ["doc"]}}},
    {"type": "function", "function": {
        "name": "dn_confirm_pick", "description": "确认出库单的拣货（自动取待拣任务）",
        "parameters": {"type": "object", "properties": {
            "doc": {"type": "string"}}, "required": ["doc"]}}},
    {"type": "function", "function": {
        "name": "asn_sort_settle", "description": "入库单分拣结算（按明细数量）",
        "parameters": {"type": "object", "properties": {
            "doc": {"type": "string"}}, "required": ["doc"]}}},
    {"type": "function", "function": {
        "name": "asn_putaway", "description": "入库单上架到指定库位（按明细数量）",
        "parameters": {"type": "object", "properties": {
            "doc": {"type": "string"}, "bin": {"type": "string"}},
            "required": ["doc", "bin"]}}},
    {"type": "function", "function": {
        "name": "dn_pod", "description": "签收已发运的出库单（按明细数量全收）",
        "parameters": {"type": "object", "properties": {
            "doc": {"type": "string"}}, "required": ["doc"]}}},
    {"type": "function", "function": {
        "name": "dn_allocate_all", "description": "批量分配所有待分配出库单",
        "parameters": {"type": "object", "properties": {}}}},
    {"type": "function", "function": {
        "name": "staff_create", "description": "新建员工",
        "parameters": {"type": "object", "properties": {
            "staff_name": {"type": "string"}, "staff_type": {"type": "string"}},
            "required": ["staff_name"]}}},
    {"type": "function", "function": {
        "name": "dn_cancel", "description": "取消出库单（可带原因）",
        "parameters": {"type": "object", "properties": {
            "doc": {"type": "string"}, "reason": {"type": "string"}}, "required": ["doc"]}}},
    {"type": "function", "function": {
        "name": "warehouse_create", "description": "新建仓库",
        "parameters": {"type": "object", "properties": {
            "warehouse_name": {"type": "string"}}, "required": ["warehouse_name"]}}},
    {"type": "function", "function": {
        "name": "bin_create", "description": "新建库位",
        "parameters": {"type": "object", "properties": {
            "bin_name": {"type": "string"}}, "required": ["bin_name"]}}},
    {"type": "function", "function": {
        "name": "stock_adjust", "description": "盘点调账：把某库位某商品账面数量改为实盘数量（必须给原因）",
        "parameters": {"type": "object", "properties": {
            "goods_code": {"type": "string"}, "bin": {"type": "string"},
            "actual_qty": {"type": "integer"}, "reason": {"type": "string"}},
            "required": ["goods_code", "bin", "actual_qty", "reason"]}}},
    {"type": "function", "function": {
        "name": "customer_create", "description": "新建客户",
        "parameters": {"type": "object", "properties": {
            "customer_name": {"type": "string"}}, "required": ["customer_name"]}}},
    {"type": "function", "function": {
        "name": "supplier_create", "description": "新建供应商",
        "parameters": {"type": "object", "properties": {
            "supplier_name": {"type": "string"}}, "required": ["supplier_name"]}}},
    {"type": "function", "function": {
        "name": "dn_create", "description": "新建出库单",
        "parameters": {"type": "object", "properties": {
            "dn_code": {"type": "string"}, "customer": {"type": "string"}},
            "required": ["dn_code", "customer"]}}},
    {"type": "function", "function": {
        "name": "dn_add_line", "description": "给出库单加明细",
        "parameters": {"type": "object", "properties": {
            "dn_code": {"type": "string"}, "goods_code": {"type": "string"},
            "qty": {"type": "integer"}}, "required": ["dn_code", "goods_code", "qty"]}}},
    {"type": "function", "function": {
        "name": "stock_move", "description": "库位移库",
        "parameters": {"type": "object", "properties": {
            "goods_code": {"type": "string"}, "from_bin": {"type": "string"},
            "to_bin": {"type": "string"}, "qty": {"type": "integer"}},
            "required": ["goods_code", "from_bin", "to_bin", "qty"]}}},
    {"type": "function", "function": {
        "name": "dn_dispatch", "description": "发运出库单（需要司机名）",
        "parameters": {"type": "object", "properties": {
            "doc": {"type": "string"}, "driver": {"type": "string"}},
            "required": ["doc", "driver"]}}},
]

_TOOL_TO_ACTION = {
    "asn_receive": "asn.receive",
    "asn_start_sorting": "asn.start_sorting",
    "goods_create": "goods.create",
    "dn_allocate": "dn.allocate",
    "dn_confirm_pick": "dn.pick",
    "dn_dispatch": "dn.dispatch",
    "customer_create": "customer.create",
    "supplier_create": "supplier.create",
    "dn_create": "dn.create",
    "dn_add_line": "dn.add_line",
    "stock_move": "stock.move",
    "stock_adjust": "stock.adjust",
    "dn_cancel": "dn.cancel",
    "warehouse_create": "warehouse.create",
    "bin_create": "bin.create",
    "dn_pod": "dn.pod",
    "asn_sort_settle": "asn.sort_settle",
    "asn_putaway": "asn.putaway",
    "dn_allocate_all": "dn.allocate_all",
    "staff_create": "staff.create",
}
_SYSTEM = ("你是仓库系统的 AI 操作员。只能通过给定工具做事，不要编造单号或数量。"
           "用户只是提问就正常回答，并说明你查不到实时数据、需要走查询。回答用简体中文，简短。")


def llm_try(tenant: str, agent_id: str, staff_id, text: str, client=None,
            provider_name: str | None = None) -> dict | None:
    """配了模型就走模型：让它选工具，执行后把结果回给模型做收尾。

    没有任何 provider 时返回 None（调用方继续走规则）。

    安全闸（模型不可信，不能让它无限发号施令）：
    - 最多 3 轮、最多 3 个动作；
    - 同一 (工具, 参数) 只执行一次（模型重复调用不重复执行）；
    - 轮数用完还在要工具 → 再要一次纯文字收尾（不再给工具）。
    """
    prov = llm.choose_provider(provider_name)
    if prov is None:
        return None

    messages = [{"role": "system", "content": _SYSTEM},
                {"role": "user", "content": text}]
    results: list[dict] = []
    final_text = ""
    seen: set[tuple[str, str]] = set()
    total = 0
    MAX_ROUNDS, MAX_ACTIONS = 3, 3

    for _ in range(MAX_ROUNDS):
        out = llm.complete(messages, tools=TOOLS, provider=prov)
        calls = out.get("tool_calls") or []
        if not calls:
            final_text = (out.get("content") or "").strip()
            break

        for call in calls[:3]:
            fn = call.get("function", {})
            action = _TOOL_TO_ACTION.get(fn.get("name"))
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = {}

            if action is None:
                r = {"ok": False, "action": str(fn.get("name")),
                     "reply": "模型要求了不存在的工具", "evidence": []}
            elif total >= MAX_ACTIONS:
                r = {"ok": False, "action": action,
                     "reply": f"本轮最多执行 {MAX_ACTIONS} 个动作，已忽略多余请求。",
                     "evidence": []}
            else:
                key = (action, json.dumps(args, ensure_ascii=False, sort_keys=True))
                if key in seen:
                    r = {"ok": False, "action": action,
                         "reply": "重复请求已跳过（同一动作同一参数只执行一次）。",
                         "evidence": []}
                else:
                    seen.add(key)
                    total += 1
                    r = execute(tenant, agent_id, staff_id, action, args, client=client)
            results.append(r)
            messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
            messages.append({"role": "tool", "tool_call_id": call.get("id", ""),
                             "content": json.dumps(r, ensure_ascii=False)})
    else:
        # 轮次用完仍在要工具：要一次纯文字收尾（不给 tools）
        tail = llm.complete(messages, provider=prov)
        final_text = (tail.get("content") or "").strip()

    executed = [r for r in results if r.get("ok")]
    lines = [r["reply"] for r in results]
    reply = final_text or "\n".join(lines) or "模型没有给出可执行的步骤。"
    ev = [e for r in results for e in r.get("evidence", [])]
    ev.append(f"model={prov.name}/{prov.model}")
    return {"reply": reply, "evidence": ev,
            "provider": prov.name,
            "executed": [r.get("action") for r in executed]}
