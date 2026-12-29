"""集成层的数据模型：待外发事件 + 入站水位 + 字段映射。

三张表对应三个必须解决的问题，缺一不可：

1. `outbox_event` —— **出站不丢**。业务事务里写它，投递器在事务外读它。
   丢了它就等于 ERP 永远不知道货动过。
2. `sync_cursor` —— **入站不漏**。记"上次同步到哪个时间点"，而不是
   "同步最近一小时"。后者在系统停机两小时后会永久丢掉中间那段。
3. `field_mapping` —— **换 ERP 不改代码**。字段名与转换方式配置化，
   第二个客户换一套 ERP 时只需要配数据，不需要动领域层。

三张表的共同克制：都不存业务事实的副本。业务事实在 `stock_move`、
`core_state_transition` 里，这里只存"要把哪条事实告诉谁、进行到哪一步"。
多了副本就多一个会不一致的真相。
"""

from django.db import models

from domain.outbox import OutboxState


class OutboxEvent(models.Model):
    """一条待外发的事实。

    `payload` 存**规范化后的内部字段**（sku_code/qty/bin/batch），不存 ERP 字段名。
    这样换 ERP 只改适配器里的映射，领域层与历史事件都不受影响。
    """

    tenant_id = models.CharField(max_length=64, db_index=True)
    event_type = models.CharField(max_length=32, db_index=True)
    aggregate_type = models.CharField(max_length=16)
    aggregate_no = models.CharField(max_length=64, db_index=True)
    aggregate_version = models.BigIntegerField(default=1)

    payload = models.JSONField(default=dict)
    idempotency_key = models.CharField(max_length=160)

    state = models.CharField(
        max_length=16,
        choices=[(s.value, s.value) for s in OutboxState],
        default=OutboxState.PENDING.value,
        db_index=True,
    )
    attempt = models.IntegerField(default=0)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(null=True, blank=True)
    dead_reason = models.CharField(max_length=128, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "outbox_event"
        ordering = ["id"]
        constraints = [
            # 幂等唯一保证点：撞键即代表"这条事实已经登记过"，不再产生第二条。
            models.UniqueConstraint(
                fields=["tenant_id", "idempotency_key"],
                name="uniq_outbox_idempotency",
            ),
        ]
        indexes = [
            # 投递器的取件顺序：(状态, 计划时间) 才是它真正会用的过滤条件。
            models.Index(fields=["state", "next_retry_at"], name="ix_outbox_dispatch"),
            models.Index(fields=["tenant_id", "aggregate_no"], name="ix_outbox_aggregate"),
        ]

    def __str__(self) -> str:
        return f"{self.event_type}:{self.aggregate_no} {self.state}({self.attempt})"


class SyncCursor(models.Model):
    """入站同步水位：某个来源的某类实体，已经成功处理到哪个时间点。

    **推水位的时机是整批成功入库之后**，不是开始拉之前。
    先推再拉会在批中失败时永久跳过那一段；宁可重复拉（由 upsert 幂等吸收），
    不可漏拉——WMS 少一条主数据，后面所有单据都建不出来。
    """

    tenant_id = models.CharField(max_length=64, db_index=True)
    source = models.CharField(max_length=32)
    entity = models.CharField(max_length=32)
    watermark = models.DateTimeField()
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "sync_cursor"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "source", "entity"], name="uniq_sync_cursor"
            ),
        ]

    def __str__(self) -> str:
        return f"cursor {self.source}/{self.entity}@{self.watermark:%Y-%m-%d %H:%M}"


class FieldMapping(models.Model):
    """ERP 字段 → 内部规范化字段的映射。

    `transform` 只是**预置转换器名字**，不是表达式：允许任意代码会在配置里
    埋一个可执行入口，那是最容易被利用的地方。需要新转换就加一个函数，
    由代码评审，而不是让人在数据库里写一行"能跑就行"的东西。
    """

    tenant_id = models.CharField(max_length=64, db_index=True)
    source = models.CharField(max_length=32)
    entity = models.CharField(max_length=32)
    target_field = models.CharField(max_length=64)
    source_field = models.CharField(max_length=64)
    transform = models.CharField(max_length=32, null=True, blank=True)
    required = models.BooleanField(default=False)

    class Meta:
        db_table = "field_mapping"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "source", "entity", "target_field"],
                name="uniq_field_mapping",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.entity}.{self.target_field} <- {self.source_field}"
