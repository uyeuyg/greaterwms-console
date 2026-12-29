"""单号分配表：把"读末号 +1"换成"锁定一行 + 分配"。

## 为什么需要

现有编号是「查本租户最后一张单 -> 取号 +1」，而 `asn_code/dn_code` 没有唯一约束。
两单同号时，明细（按 `asn_code` 字符串关联）会混在一起——两家供应商的货进同一张单。

## 设计取舍

- **按 (租户, 单据类型) 一行**，行内记 `day` 与 `last_no`：编号是"前缀+日期+序号"，
  每天从 1 开始，所以一天一行没必要，跨天时在同一条记录上把 `last_no` 归零即可。
- 分配用 `select_for_update()` 锁这一行，保证并发下**不重号**。
- 首次使用从**现有单据的最大号**初始化，避免与历史单号撞车。
- 编号格式**保持原样**（不补零）：`ASN` + `YYYYMMDD` + 序号。改成补零会改变打印/扫码的既有习惯，
  属于没必要的行为变更。
- 序号只增不减：删单不回收号。回收号会让"曾存在过的单号"复活，追溯时更乱。
"""

from __future__ import annotations

from django.db import IntegrityError, transaction
from django.utils import timezone

from core.models import DocNumberSeq

__all__ = ["next_doc_code"]


# 单据类型 -> (前缀, 对应模型, 取号字段)
_DOC_TYPES = {
    "ASN": ("ASN", "asn.models", "AsnListModel", "asn_code"),
    "DN": ("DN", "dn.models", "DnListModel", "dn_code"),
}


def _max_existing(tenant_id: str, doc_type: str, prefix: str, day: str) -> int:
    """存量单据里的当天最大序号（用于首次初始化，避免与历史号撞车）。"""
    module = __import__(_DOC_TYPES[doc_type][1], fromlist=[_DOC_TYPES[doc_type][2]])
    model = getattr(module, _DOC_TYPES[doc_type][2])
    field = _DOC_TYPES[doc_type][3]

    head = f"{prefix}{day}"
    codes = model.objects.filter(
        openid=tenant_id, is_delete=False, **{f"{field}__startswith": head}
    ).values_list(field, flat=True)

    best = 0
    for code in codes:
        tail = str(code)[len(head):]
        if tail.isdigit():
            best = max(best, int(tail))
    return best


def next_doc_code(tenant_id: str, doc_type: str) -> str:
    """分配一个单号（并发安全）。失败不返回重复号，宁可抛错。"""
    if doc_type not in _DOC_TYPES:
        raise ValueError(f"未知单据类型：{doc_type}")

    prefix = _DOC_TYPES[doc_type][0]
    day = timezone.now().strftime("%Y%m%d")

    with transaction.atomic():
        row = (
            DocNumberSeq.objects.select_for_update()
            .filter(tenant_id=tenant_id, doc_type=doc_type)
            .first()
        )
        if row is None:
            seed = _max_existing(tenant_id, doc_type, prefix, day)
            try:
                # 必须用嵌套 atomic（savepoint）：IntegrityError 会污染外层事务，
                # 在同一事务里继续查询会报 TransactionManagementError。
                with transaction.atomic():
                    row = DocNumberSeq.objects.create(
                        tenant_id=tenant_id, doc_type=doc_type, day=day, last_no=seed,
                    )
            except IntegrityError:
                # 并发首次使用：对方刚插入，重新取并加锁
                row = (
                    DocNumberSeq.objects.select_for_update()
                    .get(tenant_id=tenant_id, doc_type=doc_type)
                )

        if row.day != day:
            row.day = day
            row.last_no = _max_existing(tenant_id, doc_type, prefix, day)

        row.last_no += 1
        row.save(update_fields=["day", "last_no"])
        return f"{prefix}{day}{row.last_no}"
