"""应用服务：把"一次合法状态迁移"落成数据库事实。

分工：
- 合法性判断在 domain（纯逻辑，可脱离数据库测试）
- 事务边界、行锁、审计落库在这里
- 视图层只负责鉴权、取数、序列化，不判断状态

事务内的顺序固定：锁单据行 -> 校验并计算目标状态 -> 写状态 -> 追加审计。
任一步失败整体回滚，因此不存在"状态变了但没有审计"的中间态。
"""

from typing import Callable, Optional

from django.db import transaction

from core.models import StateTransition
from domain.audit import TransitionFact, hash_payload
from domain.documents import DocType
from domain.machine import MACHINES

__all__ = ["apply_transition"]


def apply_transition(
    *,
    doc_model,
    pk,
    doc_no: str,
    event: str,
    operator_id: str,
    state_field: str,
    payload=None,
    tenant_field: str = "openid",
    machine=None,
    doc_type=None,
    precondition: Optional[Callable[[], None]] = None,
):
    """执行一次状态迁移并写审计。

    :param doc_model: 单据模型类（如 AsnListModel）
    :param pk: 主键；在事务内以 select_for_update 重新读取，避免用旧快照做判断
    :param doc_no: 单号（审计维度，不用主键，便于跨库对账）
    :param state_field: 模型上的状态列名（如 asn_status）
    :param machine: 指定状态机；不传则按 doc_type 取
    :param precondition: 业务前置校验回调，在**状态合法性通过之后**、写库之前执行。
        顺序很重要：重复确认必须先报 409（状态不允许），而不是先报 422（缺明细），
        否则真正的冲突会被前置条件掩盖。
    :returns: (doc, fact)
    :raises IllegalTransition: 当前状态不接受该事件
    """
    if machine is None:
        if doc_type is None:
            raise ValueError("必须提供 machine 或 doc_type 之一")
        machine = MACHINES[DocType(doc_type)]

    with transaction.atomic():
        doc = doc_model.objects.select_for_update().get(pk=pk)

        current = machine.state_from_code(getattr(doc, state_field))
        target = machine.apply(current, event)

        if precondition is not None:
            precondition()

        setattr(doc, state_field, machine.code_of(target))
        doc.save(update_fields=[state_field])

        tenant_id = str(getattr(doc, tenant_field))
        doc_type_value = machine.table.doc_type.value
        seq = (
            StateTransition.objects.filter(
                tenant_id=tenant_id, doc_type=doc_type_value, doc_no=doc_no
            ).count()
            + 1
        )

        fact = TransitionFact(
            tenant_id=tenant_id,
            doc_type=doc_type_value,
            doc_no=doc_no,
            seq=seq,
            from_state=current.key,
            to_state=target.key,
            event=event,
            operator_id=operator_id,
            payload_hash=hash_payload(payload),
        )
        StateTransition.objects.create(**fact.as_row())

    return doc, fact
