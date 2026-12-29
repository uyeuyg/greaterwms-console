"""端口（Port）：WMS 要外部系统做的事，只声明不实现。

为什么先定接口而不是先写易助适配器：如果先照着易助的接口文档写实现，字段名、
鉴权方式、分页习惯会悄悄渗进调用方；等第二个 ERP 进来时，改的是调用方而不是
新增一个适配器。先定接口，等于先把"哪些是 WMS 的需求"和"哪些是易助的脾气"分开。

约定：适配器**只做翻译与传输**，不做业务判断。库存该不该动、单据能不能取消，
是领域层的决定；适配器拿到"这批货已入库，请记账"这样的规范化事实，
把它变成 SOAP/REST/SQL 的某次调用即可。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class DeliveryResult:
    """一次投递的结果。

    `retryable` 是最重要的一个字段，它决定这条事件是"过几分钟再试"还是"进 DEAD 等人看"。
    判断错的两个方向都很难受：
    - 把不可重试的错判成可重试 → 队列里堆满永远不会成功的事件，真正的问题被噪声淹没；
    - 把可重试的错判成不可重试 → 一次网络抖动就让一批事件进 DEAD，要人工重投。
    """

    ok: bool
    retryable: bool = True
    error: str | None = None


class ErpPort:
    """外部系统适配器的接口。

    刻意只留一个方法：`push_event`。多留 `pull_master_data` 之类看起来更完整，
    但入站同步的时序（水位推进、整批成功才提交）属于调用方语义，塞进适配器会让
    每个新适配器都要重新实现一遍同样的时序，且很容易实现错。
    """

    source_name: str = "unknown"

    def push_event(self, event_type: str, payload: dict, idempotency_key: str) -> DeliveryResult:
        """推送一条规范化事件。

        实现方必须把 `idempotency_key` 带给对端（或自行记录回执），
        否则对端无法去重，重投就会变成两张单。
        """
        raise NotImplementedError


class NullPort(ErpPort):
    """不接任何外部系统的实现，用于"还没对接 ERP"的租户。

    它**成功返回**而不是抛错：让事件走完生命周期并被标记 SENT，
    这样切换到真实适配器之前的账是干净的——否则队列里会积一堆
    永远 PENDING 的事件，接入那天再一次性全部涌出。
    """

    source_name = "null"

    def push_event(self, event_type: str, payload: dict, idempotency_key: str) -> DeliveryResult:
        return DeliveryResult(ok=True)
