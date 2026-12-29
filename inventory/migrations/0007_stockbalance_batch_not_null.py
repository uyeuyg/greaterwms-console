"""把 stock_balance.batch_id 从「可空」改为「非空 + 哨兵 0」。

## 为什么只改这一张表

- `stock_balance.batch_id` 是**业务唯一键的一部分**（tenant/warehouse/bin/sku/batch/quality/business）。
  PG 认为 NULL 互不相等，键在 NULL 时形同不存在——同一库位并发入库能建出多行，
  而 `available_qty()` 只取第一行，账面直接少算。
- `stock_move.batch_id`：历史流水的批次快照，允许为空（当时不知道批次）。
- `stock_allocation.batch_id`：NULL 表示**尚未硬分配批次**，是语义，不是缺失。

一刀切把三张表都改非空，会把"未硬分配"和"无批次"混成一个值。

## 为什么光有 save() 归一不够

`StockBalance.save()` 已把 None 落成 0，但 `bulk_create`、原生 SQL、`queryset.update()`
都**不经过 save()**。上一版的迁移把存量洗干净了，入口却没锁——
下一次批量写入就能再造出 NULL，约束再次失效。所以必须落到列约束上：
违规写入**当场报错**，而不是悄悄建出重复行。

## 顺序

先检查存量有没有 NULL（有就中止，避免"改到一半失败"），再 AlterField。
存量清理是 0006 的职责，这里只做校验。

## 可逆性

反向只是把列改回可空，不产生任何数据变化——原来的 NULL 值本就不该存在。
"""

from django.db import migrations, models


def check_no_nulls(apps, schema_editor):
    StockBalance = apps.get_model("inventory", "StockBalance")
    remaining = StockBalance.objects.filter(batch_id__isnull=True).count()
    if remaining:
        raise RuntimeError(
            f"仍存在 {remaining} 条 batch_id=NULL 的库存行。"
            "请先执行 0006（归一到哨兵 0）再跑本迁移；"
            "直接 AlterField 会在迁移中途失败，且失败点难以判断。"
        )


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0006_normalise_batch_null_to_sentinel"),
    ]

    operations = [
        migrations.RunPython(check_no_nulls, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="stockbalance",
            name="batch_id",
            field=models.BigIntegerField(default=0),
        ),
    ]
