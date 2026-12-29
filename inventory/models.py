"""库存账本：余额投影 + 移动流水。

两张表的分工：
- `stock_balance`：当前每个(库位, SKU, 批次, 质量, 锁定)下有多少，读多写多，可重算；
- `stock_move`：每一笔转移的流水，只追加、不可改删，带出/入两侧结余。

为什么流水要带结余：链式校验。"上一笔结余 + 本笔 = 本笔结余" 任何一处断裂，
都能被对账任务定位到具体那一笔，而不是只知道"总数不对"。
"""

from django.db import models

from domain.stock import BusinessState, QualityState


NO_BATCH = 0  # 哨兵：表示"无批次"。不能用 NULL，见 save() 里的说明


class StockBalance(models.Model):
    tenant_id = models.CharField(max_length=64, db_index=True)
    warehouse_id = models.BigIntegerField()
    bin_id = models.BigIntegerField()
    sku_id = models.BigIntegerField()
    # NOT NULL + 哨兵 0：NULL 在 PG 里互不相等，会让本表的业务唯一约束静默失效。
    # 光在 save() 里归一不够——bulk_create / 原生 SQL / queryset.update 都会绕过 save()。
    batch_id = models.BigIntegerField(default=NO_BATCH)
    quality_state = models.CharField(max_length=16, choices=[(s.value, s.value) for s in QualityState])
    business_state = models.CharField(max_length=16, choices=[(s.value, s.value) for s in BusinessState])
    qty = models.BigIntegerField(default=0)
    version = models.BigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        """写入前把空白批次归一为哨兵 0。

        为什么必须在模型层兜住，而不是只在 `transfers._key()` 里处理：
        账本行有很多入口（入库上架、出库、期初、演示数据、测试、运维脚本），
        只要有一个入口写了 NULL，就会出现"一行按 NULL 存、业务按 0 查"的割裂，
        表现是明明有货却报库存不足。放在模型层等于给所有入口加了同一道闸。

        为什么 NULL 不行：PG 认为 NULL 互不相等，
        `UNIQUE(..., batch_id, ...)` 在 batch_id 为 NULL 时完全失效。
        实测最小实验：同一业务键连插 3 次全部成功，表里出现 3 行；
        业务上表现为并发入库同一空库位时建出多行，而按单行读取的地方会少算。
        """
        if self.batch_id is None:
            self.batch_id = NO_BATCH
        return super().save(*args, **kwargs)

    class Meta:
        db_table = "stock_balance"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "warehouse_id", "bin_id", "sku_id", "batch_id",
                        "quality_state", "business_state"],
                name="uniq_stock_balance_key",
            ),
            models.CheckConstraint(check=models.Q(qty__gte=0), name="ck_stock_balance_qty_nonneg"),
        ]
        indexes = [
            models.Index(fields=["tenant_id", "warehouse_id", "sku_id"]),
            models.Index(fields=["tenant_id", "bin_id"]),
        ]

    def __str__(self) -> str:
        return f"bin{self.bin_id}/sku{self.sku_id} {self.quality_state}/{self.business_state}={self.qty}"


class StockMove(models.Model):
    """一笔库存变动。只追加：不允许 update 业务字段，也不允许 delete（见 clean/DB 约束）。

    `from_*` 或 `to_*` 允许一端为空，表示与外部交换（期初/盘盈/出库交付）。
    两端同时为空被 CHECK 约束拒绝。
    """

    tenant_id = models.CharField(max_length=64, db_index=True)
    warehouse_id = models.BigIntegerField()
    sku_id = models.BigIntegerField()
    batch_id = models.BigIntegerField(null=True, blank=True)

    from_bin_id = models.BigIntegerField(null=True, blank=True)
    from_quality = models.CharField(max_length=16, null=True, blank=True)
    from_business = models.CharField(max_length=16, null=True, blank=True)
    to_bin_id = models.BigIntegerField(null=True, blank=True)
    to_quality = models.CharField(max_length=16, null=True, blank=True)
    to_business = models.CharField(max_length=16, null=True, blank=True)

    qty = models.BigIntegerField()
    from_balance_after = models.BigIntegerField(null=True, blank=True)
    to_balance_after = models.BigIntegerField(null=True, blank=True)

    ref_type = models.CharField(max_length=16)
    ref_no = models.CharField(max_length=64)
    ref_line_no = models.IntegerField(default=0)
    idempotency_key = models.CharField(max_length=128)
    operator_id = models.CharField(max_length=64)
    reason_code = models.CharField(max_length=32, null=True, blank=True)
    occurred_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "stock_move"
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "idempotency_key"],
                name="uniq_stock_move_idempotency",
            ),
            models.CheckConstraint(check=models.Q(qty__gt=0), name="ck_stock_move_qty_positive"),
            # 至少一侧有位置：不允许"从无处来到无处去"
            models.CheckConstraint(
                check=models.Q(from_bin_id__isnull=False) | models.Q(to_bin_id__isnull=False),
                name="ck_stock_move_has_a_side",
            ),
        ]
        indexes = [
            models.Index(fields=["tenant_id", "sku_id", "occurred_at"]),
            models.Index(fields=["ref_type", "ref_no"]),
        ]

    def __str__(self) -> str:
        return f"{self.ref_type}:{self.ref_no} {self.qty} bin{self.from_bin_id}->bin{self.to_bin_id}"


class ReconcileRun(models.Model):
    """每次对账的快照。

    为什么要落表：影子期需要"连续多少天零差异"这个判据，只打印到 stdout 无法回看，
    也无法证明当时到底是什么状态。快照还让差异可以回溯到具体某一天、某个租户。
    """

    tenant_id = models.CharField(max_length=64, db_index=True)
    diff_count = models.IntegerField(default=0)
    stocklist_diff_count = models.IntegerField(default=0)
    stockbin_diff_count = models.IntegerField(default=0)
    detail = models.JSONField(default=dict, blank=True)
    ran_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "inventory_reconcile_run"
        ordering = ["-ran_at"]
        indexes = [models.Index(fields=["tenant_id", "ran_at"])]

    def __str__(self) -> str:
        return f"reconcile {self.tenant_id} diffs={self.diff_count} @{self.ran_at:%Y-%m-%d %H:%M}"


class AllocationState(models.TextChoices):
    """预占的生命周期。

    只有 OPEN/ALLOCATED 占用可用量；PICKED 已经落到具体库位（货还在库但已被绑定）；
    SHIPPED/RELEASED 不再占用。状态只能前进，不允许回退——回退等于撤销已发生的作业。
    """

    OPEN = "open", "待分配"
    ALLOCATED = "allocated", "已预占"
    PICKED = "picked", "已拣"
    SHIPPED = "shipped", "已发运"
    RELEASED = "released", "已释放"


ACTIVE_ALLOCATION_STATES = (
    AllocationState.OPEN.value,
    AllocationState.ALLOCATED.value,
    AllocationState.PICKED.value,
)

# 只有"尚未拣出"的预占才占用可用量。
# `picked` 表示货已离开可用区（进了已拣暂存），若仍算占用，可用量会被重复扣一次甚至变负。
BLOCKING_ALLOCATION_STATES = (
    AllocationState.OPEN.value,
    AllocationState.ALLOCATED.value,
)


class StockAllocation(models.Model):
    """出库预占：一条单据行占用多少某个 SKU 的可用量。

    为什么单独建表而不动库存余额：
    - 预占是**承诺**，不是实物位移。把货"移到冻结桶"会让账面看起来少了一批货，
      而实际货架上没动，盘点时必然打架；
    - 可用量因此改为**推导**：可用 = 合格可用余额（非暂存库位）- 活跃预占量。

    一行为一张单据的一行；同一单据行重复预占会被唯一约束挡住。
    """

    tenant_id = models.CharField(max_length=64, db_index=True)
    warehouse_id = models.BigIntegerField(null=True, blank=True)
    doc_type = models.CharField(max_length=8, default="dn")
    doc_no = models.CharField(max_length=64)
    line_no = models.IntegerField(default=1)
    sku_id = models.BigIntegerField()

    qty = models.BigIntegerField()
    state = models.CharField(
        max_length=16, choices=[(s.value, s.label) for s in AllocationState],
        default=AllocationState.ALLOCATED.value,
    )

    # 硬分配（落到具体库位/批次）后才填；软分配阶段为空
    bin_id = models.BigIntegerField(null=True, blank=True)
    quality_state = models.CharField(max_length=16, null=True, blank=True)
    business_state = models.CharField(max_length=16, null=True, blank=True)
    batch_id = models.BigIntegerField(null=True, blank=True)

    release_reason = models.CharField(max_length=64, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "stock_allocation"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "doc_type", "doc_no", "line_no"],
                name="uniq_allocation_doc_line",
            ),
            models.CheckConstraint(check=models.Q(qty__gt=0), name="ck_allocation_qty_positive"),
        ]
        indexes = [
            models.Index(fields=["tenant_id", "sku_id", "state"]),
            models.Index(fields=["tenant_id", "doc_no"]),
            # 热路径专用：可用量只关心"仍在占用"的行。
            # 实测原有的 (tenant, sku, state) 索引第三列不会被用上
            # （Planner 做 Filter 而非 Index Cond），10 万条终态行时查询要 27ms；
            # 部分索引把扫描范围钉在在途单据量级（几百行），与历史行数无关。
            models.Index(
                fields=["tenant_id", "sku_id"],
                name="idx_alloc_active",
                condition=models.Q(state__in=["open", "allocated"]),
            ),
        ]

    def __str__(self) -> str:
        return f"{self.doc_type}:{self.doc_no}#{self.line_no} sku{self.sku_id} {self.qty} {self.state}"


class StockLock(models.Model):
    """预占锁行：一个 (租户, SKU) 一行，用来把并发的预占请求串行化。

    为什么需要它：`reserve()` 是"读可用量 → 判断 → 写入"的序列。两个请求同时读到
    "可用 10" 再各写 10，两笔都会通过——这就是超卖。数据库的行锁能解决，
    但锁必须有一个**稳定的行**可锁：库存余额行在零库存时可能不存在，锁不住。

    这张表每 (租户, SKU) 恒有一行（哪怕数量为 0 的库存），专门用来当锁对象。
    它不存业务数据，只承载锁语义。

    注意：SQLite 会忽略 `SELECT ... FOR UPDATE`，因此"是否真的串行化"必须在
    PostgreSQL 上验证；SQLite 的测试结果不能作为并发安全的证据。
    """

    tenant_id = models.CharField(max_length=64, db_index=True)
    sku_id = models.BigIntegerField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "stock_lock"
        constraints = [
            models.UniqueConstraint(fields=["tenant_id", "sku_id"], name="uniq_stock_lock"),
        ]

    def __str__(self) -> str:
        return f"lock {self.tenant_id}/sku{self.sku_id}"
