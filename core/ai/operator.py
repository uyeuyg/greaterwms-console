"""AI 操作员：像人一样用系统（走同一套接口），但每次写都要过权限与审批。

## 为什么走 HTTP 接口而不是内部服务

"AI 能不能操作这套系统"这个问题，答案取决于**它走的是不是人走的那条路**。
直接调服务层会绕过：租户校验、状态机前置条件、旧计数同步、审计留痕——
于是测试全绿、上线就错。走接口则天然只能做人能做的事，错也只错在人也会错的地方。

## 与人的区别只保留在"身份"上

- 请求头 `TOKEN` = 租户（和人一样）；
- 请求头 `OPERATOR` = 员工号（和人一样）；
- 审计里操作人记作 `ai:<agent_id>`（人能区分出这是 AI 做的）。

## 调用方

`client` 只需提供 `request(method, path, payload)` 返回 `(status, body)`。
测试里用 DRF 的 APIClient；演练脚本里可以用 urllib 指向真实服务——同一份逻辑。
"""

from __future__ import annotations

from typing import Any, Protocol

from core.ai.policy import AiDenied, agent_action_id, authorize
from core.models import OpsLog

__all__ = ["AiOperator", "HttpClient"]


class HttpClient(Protocol):
    def request(self, method: str, path: str, payload: dict | None) -> tuple[int, Any]:
        ...


class AiOperator:
    def __init__(self, *, client: HttpClient, tenant_id: str, agent_id: str,
                 staff_id: str | int):
        self.client = client
        self.tenant_id = tenant_id
        self.agent_id = agent_id
        self.staff_id = str(staff_id)
        self.steps: list[dict] = []      # 过程记录：给"实测日志"用，不参与判定

    # ---------- 基本动作 ----------
    def _do(self, method: str, path: str, payload: dict | None, *,
            capability: str, target: str = "") -> Any:
        authorize(tenant_id=self.tenant_id, agent_id=self.agent_id,
                  capability=capability, target=target)

        http_status, body = self.client.request(method, path, payload)

        # 这套接口的错误是 **HTTP 200 + body.status_code**（既有约定，前端读 body）。
        # 只信 HTTP 状态会把 4xx/5xx 记成"操作成功"——审计表里就多一条假成功。
        body_status = body.get("status_code") if isinstance(body, dict) else None
        status = int(body_status or http_status)

        self.steps.append({"capability": capability, "path": path,
                           "method": method, "status": status})
        if status >= 400:
            # 失败不记 ai_action（那是"做成了"），记 ai_denied 并带上游原因
            OpsLog.objects.create(
                tenant_id=self.tenant_id,
                action="ai_denied",
                operator_id=agent_action_id(self.agent_id),
                note=f"{capability} {method} {path} 上游拒绝 {status}"[:255],
                payload={"target": target, "status": status,
                         "detail": str(body)[:200]},
            )
            raise AiDenied("upstream_rejected",
                           f"{path} 返回 {status}：{str(body)[:200]}")

        OpsLog.objects.create(
            tenant_id=self.tenant_id,
            action="ai_action",
            operator_id=agent_action_id(self.agent_id),
            note=f"{capability} {method} {path} -> {status}"[:255],
            payload={"target": target, "status": status},
        )
        return body

    # ---------- 入库链 ----------
    def create_asn(self, payload: dict, custom_code: str | None = None) -> Any:
        """建入库单。`custom_code` 用于 ERP 指定单号（接口的 `?custom_asn=`）。

        不给时由分配器生成 —— 调用方要**以返回的单号为准**，不要假设自己传的号。
        """
        path = "/asn/list/"
        if custom_code:
            path += f"?custom_asn={custom_code}"
        return self._do("POST", path, payload,
                        capability="asn.create",
                        target=custom_code or payload.get("asn_code", ""))

    def add_lines(self, payload: dict) -> Any:
        return self._do("POST", "/asn/detail/", payload,
                        capability="asn.create", target=payload.get("asn_code", ""))

    def receive(self, doc_no: str, pk: int, payload: dict | None = None) -> Any:
        return self._do("POST", f"/asn/preload/{pk}/", payload or {},
                        capability="asn.receive", target=doc_no)

    def start_sorting(self, doc_no: str, pk: int) -> Any:
        return self._do("POST", f"/asn/presort/{pk}/", {},
                        capability="asn.sort", target=doc_no)

    def settle_sorting(self, doc_no: str, payload: dict) -> Any:
        return self._do("PUT", "/asn/sorted/", payload,
                        capability="asn.sort", target=doc_no)

    def putaway(self, doc_no: str, payload: dict) -> Any:
        return self._do("PUT", "/asn/movetobin/", payload,
                        capability="asn.putaway", target=doc_no)

    # ---------- 主数据（用户确认：允许 AI 改主数据） ----------
    def create_goods(self, payload: dict) -> Any:
        """新建物料。该接口必填字段多，未给的填 0 / 空串，不理解的字段不猜。"""
        body = {
            "goods_code": payload.get("goods_code", ""),
            "goods_desc": payload.get("goods_desc", ""),
            "goods_supplier": payload.get("goods_supplier", "") or "",
            "goods_weight": float(payload.get("goods_weight", 0) or 0),
            "goods_w": float(payload.get("goods_w", 0) or 0),
            "goods_d": float(payload.get("goods_d", 0) or 0),
            "goods_h": float(payload.get("goods_h", 0) or 0),
            "unit_volume": float(payload.get("unit_volume", 0) or 0),
            "goods_unit": payload.get("goods_unit", "件") or "件",
            "goods_class": payload.get("goods_class", ""),
            "goods_brand": payload.get("goods_brand", ""),
            "goods_color": payload.get("goods_color", ""),
            "goods_shape": payload.get("goods_shape", ""),
            "goods_specs": payload.get("goods_specs", ""),
            "goods_origin": payload.get("goods_origin", ""),
            "goods_cost": float(payload.get("goods_cost", 0) or 0),
            "goods_price": float(payload.get("goods_price", 0) or 0),
            "creater": self.staff_id,
            "bar_code": payload.get("bar_code", "") or "",
        }
        return self._do("POST", "/goods/", body, capability="goods.create",
                        target=body["goods_code"])

    # ---------- 出库链 ----------
    def create_dn(self, payload: dict, custom_code: str | None = None) -> Any:
        path = "/dn/list/"
        if custom_code:
            path += f"?custom_dn={custom_code}"
        return self._do("POST", path, payload, capability="dn.create",
                        target=custom_code or payload.get("dn_code", ""))

    def add_dn_lines(self, payload: dict) -> Any:
        return self._do("POST", "/dn/detail/", payload, capability="dn.create",
                        target=payload.get("dn_code", ""))

    def release_dn(self, doc_no: str, pk: int) -> Any:
        """下达预订单：1 -> 2（release）。之后才能分配。"""
        return self._do("POST", f"/dn/neworder/{pk}/", {}, capability="dn.create",
                        target=doc_no)

    def allocate_dn(self, doc_no: str, pk: int) -> Any:
        """分配：生成拣货任务，明细 2→3。"""
        return self._do("PUT", f"/dn/orderrelease/{pk}/", {},
                        capability="dn.allocate", target=doc_no)

    def confirm_pick(self, doc_no: str, pk: int, goods_data: list[dict]) -> Any:
        """确认拣货：goodsData 行需含 goods_code / pick_qty（bin_name、t_code 有则带）。"""
        return self._do("POST", f"/dn/picked/{pk}/", {"goodsData": goods_data},
                        capability="dn.pick", target=doc_no)

    def dispatch_dn(self, doc_no: str, pk: int, driver: str) -> Any:
        """发运：需要司机名（接口会校验司机存在）。"""
        return self._do("POST", f"/dn/dispatch/{pk}/", {"driver": driver},
                        capability="dn.dispatch", target=doc_no)

    # ---------- 主数据：客户 / 供应商 ----------
    def create_customer(self, payload: dict) -> Any:
        # 接口必填：名称 + 城市/地址/联系人/负责人/等级。命令只给名称时，其余填“未填”/1，不猜。
        def _v(k, d=""):
            v = payload.get(k)
            return v if v not in (None, "") else d

        body = {"customer_name": _v("customer_name"),
                "customer_city": _v("customer_city", "未填"),
                "customer_address": _v("customer_address", "未填"),
                "customer_contact": _v("customer_contact", "未填"),
                "customer_manager": _v("customer_manager", "未填"),
                "customer_level": int(_v("customer_level", 1)),
                "creater": self.staff_id}
        return self._do("POST", "/customer/", body, capability="customer.create",
                        target=body["customer_name"])

    def create_supplier(self, payload: dict) -> Any:
        def _v(k, d=""):
            v = payload.get(k)
            return v if v not in (None, "") else d

        body = {"supplier_name": _v("supplier_name"),
                "supplier_city": _v("supplier_city", "未填"),
                "supplier_address": _v("supplier_address", "未填"),
                "supplier_contact": _v("supplier_contact", "未填"),
                "supplier_manager": _v("supplier_manager", "未填"),
                "supplier_level": int(_v("supplier_level", 1)),
                "creater": self.staff_id}
        return self._do("POST", "/supplier/", body, capability="supplier.create",
                        target=body["supplier_name"])

    # ---------- 移库 ----------
    def move_bin(self, row_pk: int, goods_code: str, from_bin: str, to_bin: str,
                 qty: int, request_id: str = "") -> Any:
        """单条移库：`POST /stock/bin/{pk}/`（pk 是库位明细行 id）。"""
        payload = {"goods_code": goods_code, "move_to_bin": to_bin, "move_qty": int(qty)}
        if request_id:
            payload["request_id"] = request_id
        return self._do("POST", f"/stock/bin/{row_pk}/", payload,
                        capability="stock.move", target=f"{from_bin}->{to_bin}")

    # ---------- 盘点调账 ----------
    def adjust_stock(self, *, bin_name: str, goods_code: str, actual_qty: int,
                     reason: str, dry_run: bool = False) -> Any:
        """把某库位某商品账面改为实盘（新受控入口；服务侧校验与 CLI 同一套）。"""
        return self._do("POST", "/inventory/adjust/", {
            "bin": bin_name, "goods_code": goods_code, "actual_qty": int(actual_qty),
            "reason": reason, "dry_run": dry_run,
        }, capability="stock.adjust", target=f"{bin_name}:{goods_code}")

    # ---------- 取消 / 仓库 / 库位 ----------
    def cancel_dn(self, doc_no: str, pk: int, reason: str = "") -> Any:
        return self._do("POST", f"/dn/cancel/{pk}/",
                        {"reason": reason or "user_cancel"},
                        capability="dn.cancel", target=doc_no)

    def create_warehouse(self, payload: dict) -> Any:
        def _v(k, d=""):
            v = payload.get(k)
            return v if v not in (None, "") else d

        body = {"warehouse_name": _v("warehouse_name"),
                "warehouse_city": _v("warehouse_city", "未填"),
                "warehouse_address": _v("warehouse_address", "未填"),
                "warehouse_contact": _v("warehouse_contact", "未填"),
                "warehouse_manager": _v("warehouse_manager", "未填"),
                "creater": self.staff_id}
        return self._do("POST", "/warehouse/", body,
                        capability="warehouse.create", target=body["warehouse_name"])

    def create_bin(self, payload: dict) -> Any:
        body = {"bin_name": payload.get("bin_name", ""),
                "bin_size": payload.get("bin_size", ""),
                "bin_property": payload.get("bin_property", ""),
                "bar_code": payload.get("bar_code", "") or "",
                "empty_label": True,
                "creater": self.staff_id}
        return self._do("POST", "/binset/", body,
                        capability="bin.create", target=body["bin_name"])

    # ---------- 签收 / 批量分配 / 员工 ----------
    def confirm_pod(self, doc_no: str, pk: int, goods_data: list[dict]) -> Any:
        return self._do("POST", f"/dn/pod/{pk}/", {"goodsData": goods_data},
                        capability="dn.pod", target=doc_no)

    def allocate_all_dn(self) -> Any:
        return self._do("POST", "/dn/orderrelease/", {}, capability="dn.allocate_all",
                        target="all")

    def create_staff(self, payload: dict) -> Any:
        def _v(k, d=""):
            v = payload.get(k)
            return v if v not in (None, "") else d

        body = {"staff_name": _v("staff_name"),
                "staff_type": _v("staff_type", "普通"),
                "check_code": int(_v("check_code", 0)),
                "creater": self.staff_id}
        return self._do("POST", "/staff/", body, capability="staff.create",
                        target=body["staff_name"])
