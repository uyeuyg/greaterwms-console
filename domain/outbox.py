"""外发事件的规则（纯 Python，无框架依赖）。

为什么单独抽这一层：集成层真正会出事的地方不是"调不通 ERP"，而是三件
发生在业务事务之外的事——**同一条业务事实被投了两次**、**断网期间的
事件丢了**、**失败的事件卡在中间没人管**。

这三件事靠调用方自觉守不住，所以规则做成纯函数，可以单测、可以穷举。
数据落库与网络投递都在别的层，这里只回答"该是什么状态、下次什么时候试"。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import Enum

# 重试节奏：1s → 2s → 4s … 上限 10 分钟。
# 为什么不用固定间隔：ERP 停机恢复往往几分钟到几十分钟，固定 1 分钟重试会在
# 恢复瞬间制造一批同时到达的请求；指数退避把压力摊开。
# 为什么要有上限：无限增长会让"恢复后本该 5 分钟补投完"变成"要等几小时"。
RETRY_BASE_SECONDS = 1
RETRY_MAX_SECONDS = 600

# 放弃条件：次数或时长任一超限即进 DEAD。
# 只按次数会在"每分钟一次、挂三天"的场景下放过；只按时长会在"瞬间大量失败"时
# 把本该重试的事件判死。两者都要，且**进 DEAD 只是停止自动重试，不删除数据**。
MAX_ATTEMPTS = 20
MAX_AGE_SECONDS = 24 * 60 * 60


class OutboxState(str, Enum):
    """外发事件的生命周期。

    只前进，不回退：SENT 之后再失败说明对端已确认过，属另一类问题
    （需要人工对账），不能简单改回 PENDING 重投。
    """

    PENDING = "PENDING"      # 待投递
    FAILED = "FAILED"        # 投递失败，等下次重试
    SENT = "SENT"            # 已成功，终态
    DEAD = "DEAD"            # 放弃自动重试，等人工介入，终态


TERMINAL_STATES = (OutboxState.SENT.value, OutboxState.DEAD.value)
RETRYABLE_STATES = (OutboxState.PENDING.value, OutboxState.FAILED.value)


def build_idempotency_key(
    tenant_id: str, event_type: str, aggregate_no: str, aggregate_version: int | str
) -> str:
    """幂等键：同一条业务事实只算出一个键。

    组成里必须有 version：同一张单据可能先后产生"收货确认"和"改单"两次事实，
    它们不该互相顶掉；而没有 version 时两次事实会算出同一个键，第二条被静默丢弃。

    用 sha256 而不是字符串拼接：键要进唯一索引，长度必须可控（单据号 + 事件名
    拼起来可能超过索引长度限制），且拼接分隔符一旦在单据号里出现就会撞键。
    """
    raw = _join_parts(tenant_id, event_type, aggregate_no, aggregate_version)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _join_parts(*parts) -> str:
    """带长度前缀拼接，杜绝"字段内容里含分隔符"导致的撞键。

    反例（真实踩到）：`("t1","x|y","A")` 与 `("t1","x","y|A")` 用 `|` 直接拼接
    得到同一个字符串，两个不同的业务事实会被当成同一条、后者被静默丢弃。
    加长度前缀后 `3:x|y` 与 `1:x` 不可能再拼成同一串。
    """
    return "|".join(f"{len(str(p))}:{p}" for p in parts)


def retry_delay_seconds(attempt: int) -> int:
    """第 n 次失败后该等多久（秒）。attempt 从 1 开始。"""
    if attempt < 1:
        raise ValueError("attempt 从 1 开始计数")
    delay = RETRY_BASE_SECONDS * (2 ** (attempt - 1))
    return min(delay, RETRY_MAX_SECONDS)


@dataclass(frozen=True)
class FailureDecision:
    """一次投递失败之后的判定结果。"""

    state: str
    next_retry_at_seconds: int | None   # None 表示不再自动重试
    reason: str


def decide_after_failure(attempt: int, age_seconds: float, retryable: bool) -> FailureDecision:
    """投递失败后：继续重试、还是判死。

    三个判死条件，任一起作用：
    1. 不可重试的错（字段映射缺列、被对端明确拒绝）——再试一百次也一样，
       继续重试只会把真正的错误埋在一堆重复失败里；
    2. 次数超限；
    3. 时间超限——防止"慢慢失败"的事件永远占着队列。

    `retryable=False` 优先于另外两条：这类错误的处理方式是修配置或改数据后人工重投，
    而不是等时间。
    """
    if not retryable:
        return FailureDecision(
            state=OutboxState.DEAD.value,
            next_retry_at_seconds=None,
            reason="不可重试的错误，直接判死待人工处理",
        )
    if attempt >= MAX_ATTEMPTS:
        return FailureDecision(
            state=OutboxState.DEAD.value,
            next_retry_at_seconds=None,
            reason=f"重试次数达上限 {MAX_ATTEMPTS}",
        )
    if age_seconds >= MAX_AGE_SECONDS:
        return FailureDecision(
            state=OutboxState.DEAD.value,
            next_retry_at_seconds=None,
            reason=f"事件存在超过 {MAX_AGE_SECONDS // 3600} 小时",
        )
    return FailureDecision(
        state=OutboxState.FAILED.value,
        next_retry_at_seconds=retry_delay_seconds(attempt),
        reason="可重试，按退避排下次",
    )


def select_dispatchable(events: list[dict]) -> list[dict]:
    """从一批候选里挑出这次真正该投的，保证**同一单据的事件不并发、不乱序**。

    输入要求：已按 (aggregate_no, id) 升序。
    规则：每个 aggregate 只放行"最靠前的那条可投事件"，后面的这次跳过。

    为什么不在数据库里用版本号丢弃乱序（那是另一层防线）：如果同一张单据的
    "入库 10 件""改成 12 件"同时投出去，对端可能先收到 12 再收到 10，
    最终状态取决于网络时序。串行化能把这个不确定性从根上去掉，代价只是
    同一单据的事件排队——单张单据的事件本来就少。

    DEAD 事件不阻塞后面的：它已经注定人工处理，若仍占位，该单据的后续
    事件会全部卡死，等于一个坏事件拖垮整条链路。
    """
    seen: set[str] = set()
    picked: list[dict] = []
    for event in events:
        # 先排除已判死的，再占用聚合名额。
        # 顺序写反（先占名额再跳过）会让一条坏事件把该单据后续事件永久卡住——
        # DEAD 已经注定人工处理，不该继续占位。
        if event["state"] == OutboxState.DEAD.value:
            continue
        aggregate = event["aggregate_no"]
        if aggregate in seen:
            continue
        seen.add(aggregate)
        picked.append(event)
    return picked
