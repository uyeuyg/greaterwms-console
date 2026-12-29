"""把无批次的库存键从 NULL 归一为哨兵 0，并合并历史上因 NULL 失效产生的重复行。

## 为什么必须做
`StockBalance.save()` 与 `transfers._key()` 都已把 `batch_id=None` 落成 0，
因为 PG 认为 NULL 互不相等，`UNIQUE(..., batch_id, ...)` 在 batch_id 为 NULL 时
完全失效（实测最小实验：同一业务键连插 3 次全部成功，表里出现 3 行）。
约束一旦失效，并发入库到同一个空库位就会建出多行，
而 `available_qty()` 只取第一行 —— 账面 4 行各 10 件、系统认为只有 10 件。

代码改了，存量数据也必须跟着改，否则新代码按 0 查不到旧行，
表现为"库里明明有货、系统报库存不足"。

## 顺序不能反（第一版就是在这里失败的）
必须先**合并**再**归一**：

    错误顺序：update(batch_id=0)  → 立刻撞 uniq_stock_balance_key
              因为表里可能同时存在 (…, NULL) 与 (…, 0)，或者多条 NULL，
              一改就产生重复键，整个迁移抛 IntegrityError 中断。

    正确顺序：先把 NULL 行按业务键分组，多余的删掉、数量并入保留行，
              再把剩下的 NULL 改成 0。

## 可逆性
反向迁移把 0 改回 NULL。注意**不拆行**：合并无法还原，
这是有意的——拆回去只会恢复那个病态状态。
"""

from django.db import migrations
from django.db.models import Count, Min, Sum

SENTINEL = 0

# 业务键：这些字段相同即视为"同一个库存位置"
BUSINESS_KEY = [
    "tenant_id", "warehouse_id", "bin_id", "sku_id",
    "batch_id", "quality_state", "business_state",
]


def _merge_duplicates(qs, null_only: bool) -> int:
    """按业务键合并重复行：保留最小 id，数量相加。返回合并掉的条数。"""
    group_key = [k for k in BUSINESS_KEY if k != "batch_id"]
    base = qs.filter(batch_id__isnull=True) if null_only else qs

    dup = (
        base.values(*group_key)
        .annotate(n=Count("id"), keep=Min("id"), total=Sum("qty"))
        .filter(n__gt=1)
    )
    merged = 0
    for row in dup:
        key = {k: row[k] for k in group_key}
        ids = list(
            base.filter(**key).values_list("id", "qty")
        )
        keep_id = min(i for i, _ in ids)
        total = sum(q for _, q in ids)
        base.filter(**key).exclude(id=keep_id).delete()
        qs.filter(id=keep_id).update(qty=total)
        merged += len(ids) - 1
    return merged


def normalise_batch_nulls(apps, schema_editor):
    StockBalance = apps.get_model("inventory", "StockBalance")
    using = schema_editor.connection.alias
    qs = StockBalance.objects.using(using)

    # 第一步：合并"全是 NULL 且业务键相同"的重复行（此时还没改值，不会撞约束）
    merged_null = _merge_duplicates(qs, null_only=True)

    # 第二步：处理"NULL 行与既有 0 行"撞键的情况——
    # 把 NULL 行的数量并入同键的 0 行，再删掉 NULL 行。
    merged_into_zero = 0
    null_rows = list(qs.filter(batch_id__isnull=True).values(*BUSINESS_KEY, "id", "qty"))
    for row in null_rows:
        key = {k: row[k] for k in BUSINESS_KEY if k != "batch_id"}
        key["batch_id"] = SENTINEL
        target = qs.filter(**key).exclude(id=row["id"]).first()
        if target is None:
            continue
        qs.filter(id=target.id).update(qty=target.qty + row["qty"])
        qs.filter(id=row["id"]).delete()
        merged_into_zero += 1

    # 第三步：剩下的 NULL 已无同键冲突，安全归一为 0
    remaining = qs.filter(batch_id__isnull=True).update(batch_id=SENTINEL)

    if merged_null or merged_into_zero or remaining:
        print(
            f"    批次归一完成：合并 NULL 重复 {merged_null} 条，"
            f"并入既有 0 行 {merged_into_zero} 条，归一 {remaining} 条"
        )


def denormalise_batch_sentinel(apps, schema_editor):
    StockBalance = apps.get_model("inventory", "StockBalance")
    using = schema_editor.connection.alias
    StockBalance.objects.using(using).filter(batch_id=SENTINEL).update(batch_id=None)


class Migration(migrations.Migration):
    dependencies = [("inventory", "0005_stocklock_stocklock_uniq_stock_lock")]

    operations = [
        migrations.RunPython(normalise_batch_nulls, denormalise_batch_sentinel),
    ]
