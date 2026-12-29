"""补数据库层默认值：让「NOT NULL DEFAULT 0」这句话在库里成立。

## 问题
Django 4.1 的 `default=` 只是**应用层**默认值：`AlterField` 只生成 `SET NOT NULL`，
不会 `SET DEFAULT`。PG 验收脚本因此报：

    [WARN] batch_id 默认值异常: None

于是文档写的 `NOT NULL DEFAULT 0` 与库里的实际状态不一致——
这正是最容易在半年后误导人的那类不一致。

## 取舍
- **不加**：任何省略该列的裸 SQL 插入会报 NOT NULL，属"响亮失败"，也不算坏；
- **加**：省略时得到哨兵 0，与"无批次"的既定语义一致。

选后者，因为 0 是这个系统里**明确约定**的"无批次"值，不是猜测；
而报错的代价是让导入脚本莫名其妙失败，且错误信息指向不了"你漏了批次"。

## 平台差异
SQLite 不支持 `ALTER COLUMN ... SET DEFAULT`，因此仅对 PostgreSQL 执行；
SQLite 只用于测试，应用层 `save()` 总会提供值。

## 可逆
反向 `DROP DEFAULT`，回到 Django 默认行为（列仍 NOT NULL）。
"""

from django.db import migrations


def set_default(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute("ALTER TABLE stock_balance ALTER COLUMN batch_id SET DEFAULT 0")


def drop_default(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute("ALTER TABLE stock_balance ALTER COLUMN batch_id DROP DEFAULT")


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0007_stockbalance_batch_not_null"),
    ]

    operations = [
        migrations.RunPython(set_default, drop_default),
    ]
