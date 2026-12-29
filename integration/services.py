"""外发事件的服务层：登记、取件、投递、收尾。

关键约束都在 `enqueue` 与 `dispatch_pending` 里，读的时候重点看注释里
"为什么不是那样"的部分——这层几乎每处简单写法背后都有一个具体的坑。
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from domain.outbox import (
    OutboxState,
    RETRYABLE_STATES,
    build_idempotency_key,
    decide_after_failure,
    select_dispatchable,
)

from .models import OutboxEvent
from .ports import DeliveryResult, ErpPort, NullPort

logger = logging.getLogger(__name__)

# 单次投递窗口：一次取多少条。
# 太大 → 单批占用内存高、失败面大；太小 → 停机后补投慢。
# 200 是"停机半小时后几分钟内补完"与"单批可控"的折中，可按实际吞吐调。
DISPATCH_BATCH_SIZE = 200


def enqueue(
    *,
    tenant_id: str,
    event_type: str,
    aggregate_type: str,
    aggregate_no: str,
    payload: dict,
    aggregate_version: int = 1,
) -> OutboxEvent:
    """把一条业务事实登记为待外发。

    **必须在业务事务内调用**（由调用方包 `transaction.atomic`）。这是整个设计的支点：
    先提交业务再单独登记事件，中间进程挂掉就出现"库存动了但 ERP 永远不知道"；
    反过来先登记后提交，事件可能指向一笔最终回滚的业务。同事务写才能同生共死。

    重复登记不报错、不产生第二条：同一幂等键命中已有记录时直接返回旧的。
    用"先查再返回"而不是"捕获唯一约束异常"，因为重复提交是常态（重试、双击），
    靠异常处理会把整个事务标记为需要回滚，反而更麻烦。
    """
    key = build_idempotency_key(tenant_id, event_type, aggregate_no, aggregate_version)
    existing = OutboxEvent.objects.filter(tenant_id=tenant_id, idempotency_key=key).first()
    if existing is not None:
        return existing

    return OutboxEvent.objects.create(
        tenant_id=tenant_id,
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_no=aggregate_no,
        aggregate_version=aggregate_version,
        payload=payload,
        idempotency_key=key,
        state=OutboxState.PENDING.value,
    )


def _due_filter(now) -> Q:
    """"现在可以投"的判定。

    PENDING 无条件可投；FAILED 要等到重试时间。
    必须显式写出 PENDING 分支而不是只写 `next_retry_at__lte=now`：
    PENDING 的 `next_retry_at` 是 NULL，而 NULL 不满足任何比较，
    只写时间条件会让新登记的事件永远取不到，队列纹丝不动。
    """
    return Q(state=OutboxState.PENDING.value) | Q(
        state=OutboxState.FAILED.value, next_retry_at__lte=now
    )


def _due_events(tenant_id: str, now, limit: int) -> list[dict]:
    """取候选事件。

    多取 4 倍：同一张单据只放行一条（见 `select_dispatchable`），
    若按 limit 精确取，单据事件扎堆的那批会被过滤到不足 limit 条。
    `created_at` 一起取回来算年龄，避免每笔事件再查一次库。
    """
    return list(
        OutboxEvent.objects.filter(tenant_id=tenant_id, state__in=RETRYABLE_STATES)
        .filter(_due_filter(now))
        .order_by("aggregate_no", "id")
        .values(
            "id", "event_type", "aggregate_no", "payload",
            "idempotency_key", "state", "attempt", "created_at",
        )[: limit * 4]
    )


def dispatch_pending(
    tenant_id: str,
    port: ErpPort | None = None,
    *,
    limit: int = DISPATCH_BATCH_SIZE,
    now=None,
) -> dict:
    """投递一批事件，返回本轮统计。

    顺序与并发：先按聚合取"每张单据最靠前的那条"再投（`select_dispatchable`），
    保证同一张单据的事件不会同时在路上——否则对端可能先收到"改成 12 件"
    再收到"入库 10 件"，最终值取决于网络时序。

    投递失败**不回滚本轮已成功的那几条**：每条事件是独立事实，成功就是成功。
    一起回滚会造成"ERP 已收到、本地仍是 PENDING"，下次重投就重复了。
    """
    port = port or NullPort()
    now = now or timezone.now()

    picked = select_dispatchable(_due_events(tenant_id, now, limit))[:limit]

    stats = {"sent": 0, "failed": 0, "dead": 0, "attempted": len(picked)}
    for event in picked:
        result = _deliver(port, event)
        if result.ok:
            _mark_sent(event["id"], now)
            stats["sent"] += 1
            continue

        attempt = event["attempt"] + 1
        age_seconds = (now - event["created_at"]).total_seconds()
        decision = decide_after_failure(
            attempt=attempt, age_seconds=age_seconds, retryable=result.retryable
        )
        _mark_failure(event["id"], attempt, result.error, decision, now)
        if decision.state == OutboxState.DEAD.value:
            stats["dead"] += 1
            logger.warning(
                "外发事件判死：%s %s 原因=%s",
                event["event_type"], event["aggregate_no"], decision.reason,
            )
        else:
            stats["failed"] += 1
    return stats


def _deliver(port: ErpPort, event: dict) -> DeliveryResult:
    """调用适配器，把"预期内的失败"和"代码写错了"分开。

    适配器抛异常时按**可重试**处理，不直接判死：网络超时、连接被拒都以异常形式
    出现，占绝大多数；真正的逻辑错误会在连续重试中稳定复现，最终被次数上限
    收进 DEAD，同样不会丢，只是晚一点被人看到。
    """
    try:
        return port.push_event(event["event_type"], event["payload"], event["idempotency_key"])
    except Exception as exc:  # 适配器边界：异常必须收住，否则整批中断
        logger.exception("适配器投递异常：%s", event["event_type"])
        return DeliveryResult(ok=False, retryable=True, error=f"{type(exc).__name__}: {exc}")


def _mark_sent(event_id: int, now) -> None:
    """标记成功。只更新这几个字段，避免把并发写入的 payload 覆盖掉。"""
    OutboxEvent.objects.filter(pk=event_id).update(
        state=OutboxState.SENT.value, sent_at=now, last_error=None
    )


def _mark_failure(event_id: int, attempt: int, error: str | None, decision, now) -> None:
    """记录失败与下次重试时间。

    `attempt` 由调用方传入而不是重新查库：一是省一次查询，二是避免
    "查到的值和判断用的值不是同一个"这种隐蔽不一致。
    """
    next_at = (
        now + timedelta(seconds=decision.next_retry_at_seconds)
        if decision.next_retry_at_seconds is not None
        else None
    )
    OutboxEvent.objects.filter(pk=event_id).update(
        state=decision.state,
        attempt=attempt,
        next_retry_at=next_at,
        last_error=(error or "")[:2000],
        dead_reason=decision.reason if decision.state == OutboxState.DEAD.value else None,
    )
