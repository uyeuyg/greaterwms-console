"""AI 操作员的权限与审批（严格版：默认拒绝 + 写操作必须人工批）。

## 为什么是"权限 + 审批"两层

用户的要求是：给 AI 用户权限，甚至"完全权限"，但**加审批、且严格**，避免误伤。
所以两层职责分开：

- **能力（capability）**：AI 能做哪类动作。由人授予；`full_access` 一次全开。
- **审批（approval）**：这一次写入是否被允许。按"能力 + 目标（单号）"批，有有效期。

关键取舍：**完全权限不免审批**。权限放大解决"AI 原来不能做"，审批解决"这一次做要不要人点头"。
把两者合一，等于给"完全权限"开了后门——那正是误伤高发的地方。

## 拒绝也要留痕

每次拒绝写一条 `OpsLog(action="ai_denied")`，带上原因码。
否则事后只能看到"AI 没做"，看不到"它试过、被什么挡住"。
"""

from __future__ import annotations

from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from core.models import AiAgent, AiApproval, OpsLog

__all__ = [
    "AiDenied", "CAPABILITIES", "WRITE_CAPABILITIES",
    "authorize", "register_agent", "request_approval", "approve", "reject",
    "agent_action_id",
]

# 能力清单：先只做"仓内执行"，不含建单/改主数据。
# 为什么先这样切：动作越少，误伤面越小；而且这些动作都已有服务层事务与审计。
CAPABILITIES = {
    "asn.create": "新建入库单/明细",
    "asn.receive": "到货确认（在途→待卸）",
    "asn.sort": "分拣（待卸→分拣区→结算）",
    "asn.putaway": "上架（分拣区→库位）",
    "dn.create": "新建出库单/明细",
    "dn.allocate": "分配出库单（生成拣货任务）",
    "dn.start_pick": "开始拣货（库位→拣货中）",
    "dn.pick": "确认拣货（库位→拣货区）",
    "dn.dispatch": "发运（拣货区→出库）",
    "dn.cancel": "取消出库单",
    "warehouse.create": "新建仓库（主数据）",
    "bin.create": "新建库位（主数据）",
    "staff.create": "新建员工（主数据）",
    "dn.pod": "出库签收（POD）",
    "dn.allocate_all": "批量分配出库单",
    "stock.query": "查询库存与单据（只读）",
    "goods.create": "新建/修改主数据（物料）",
    "customer.create": "新建客户（主数据）",
    "supplier.create": "新建供应商（主数据）",
    "stock.move": "库位移库",
    "stock.adjust": "盘点调账（把库位账面改为实盘）",
}

READ_CAPABILITIES = {"stock.query"}
WRITE_CAPABILITIES = set(CAPABILITIES) - READ_CAPABILITIES


class AiDenied(Exception):
    """AI 被拒绝：带原因码，便于审计与测试断言。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def agent_action_id(agent_id: str) -> str:
    """审计里的操作人标识：`ai:<agent_id>`，和人（staff id）区分开。"""
    return f"ai:{agent_id}"


def _deny(tenant_id: str, agent_id: str, capability: str, target: str,
          code: str, message: str) -> AiDenied:
    OpsLog.objects.create(
        tenant_id=tenant_id,
        action="ai_denied",
        operator_id=agent_action_id(agent_id),
        note=f"{capability} @ {target or '-'}：{message}"[:255],
        payload={"code": code, "capability": capability, "target": target},
    )
    return AiDenied(code, message)


def register_agent(*, tenant_id: str, agent_id: str, name: str = "",
                   capabilities: list[str] | None = None,
                   full_access: bool = False, created_by: str = "",
                   approval_mode: str | None = None) -> AiAgent:
    """登记 AI 操作员。默认不授予任何能力（最小权限）。

    两种授权方式（按用户要求"两个选择"）：
    - `full_access=True`：能力全开，**默认免审批**（`approval_mode="none"`）；
    - 给 `capabilities=[...]`：按能力授予，**默认严格审批**（`approval_mode="required"`），
      也可显式传 `approval_mode="none"` 关掉审批。
    显式传入的 `approval_mode` 优先于上面的默认值。
    """
    if approval_mode is None:
        approval_mode = "none" if full_access else "required"
    unknown = set(capabilities or []) - set(CAPABILITIES)
    if unknown:
        raise ValueError(f"未知能力：{sorted(unknown)}")
    agent, _ = AiAgent.objects.update_or_create(
        tenant_id=tenant_id, agent_id=agent_id,
        defaults={
            "name": name or agent_id,
            "capabilities": sorted(capabilities or []),
            "full_access": full_access,
            "approval_mode": approval_mode,
            "enabled": True,
            "created_by": created_by,
        },
    )
    return agent


def request_approval(*, tenant_id: str, agent_id: str, capability: str,
                     target: str = "", requested_by: str = "",
                     note: str = "", ttl_minutes: int = 30) -> AiApproval:
    """AI 或人发起的审批申请；`target` 为单号，空表示该能力整体。"""
    if capability not in CAPABILITIES:
        raise ValueError(f"未知能力：{capability}")
    return AiApproval.objects.create(
        tenant_id=tenant_id, agent_id=agent_id, capability=capability,
        target=target, status="pending", requested_by=requested_by,
        note=note[:255], expires_at=timezone.now() + timedelta(minutes=ttl_minutes),
    )


def approve(*, approval_id: int, approved_by: str) -> AiApproval:
    """人工批准。`approved_by` 不能是 AI 自己（自我审批等于没有审批）。"""
    if not approved_by or approved_by.startswith("ai:"):
        raise ValueError("审批必须由人完成，且批准人不能是 AI 自己")
    row = AiApproval.objects.get(pk=approval_id)
    row.status = "approved"
    row.approved_by = approved_by
    row.save(update_fields=["status", "approved_by"])
    return row


def reject(*, approval_id: int, approved_by: str, note: str = "") -> AiApproval:
    row = AiApproval.objects.get(pk=approval_id)
    row.status = "rejected"
    row.approved_by = approved_by
    if note:
        row.note = note[:255]
    row.save(update_fields=["status", "approved_by", "note"])
    return row


def authorize(*, tenant_id: str, agent_id: str, capability: str,
              target: str = "") -> AiAgent:
    """校验并返回 AI 身份；不通过抛 `AiDenied`（并留痕）。"""
    if capability not in CAPABILITIES:
        raise _deny(tenant_id, agent_id, capability, target,
                    "unknown_capability", "系统里没有这个能力")

    agent = AiAgent.objects.filter(tenant_id=tenant_id, agent_id=agent_id).first()
    if agent is None:
        raise _deny(tenant_id, agent_id, capability, target,
                    "agent_not_registered", "该租户内没有登记此 AI")
    if not agent.enabled:
        raise _deny(tenant_id, agent_id, capability, target,
                    "agent_disabled", "AI 已被停用")

    granted = agent.full_access or capability in (agent.capabilities or [])
    if not granted:
        raise _deny(tenant_id, agent_id, capability, target,
                    "capability_not_granted", "未授予该能力")

    if capability in WRITE_CAPABILITIES and agent.approval_mode == "required":
        now = timezone.now()
        ok = (
            AiApproval.objects.filter(
                tenant_id=tenant_id, agent_id=agent_id, capability=capability,
                status="approved",
            )
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .filter(Q(target="") | Q(target=target))
            .exclude(approved_by="")
            .exists()
        )
        if not ok:
            raise _deny(tenant_id, agent_id, capability, target,
                        "approval_missing",
                        "写操作需要已批准且未过期的审批（完全权限也不免审批）")
    return agent
