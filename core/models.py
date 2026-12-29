"""横切模型：状态迁移审计。

只追加，永不更新或删除——审计表一旦可改，就失去了审计的意义。
并发安全靠 (tenant_id, doc_type, doc_no, seq) 唯一约束兜底，而不是靠应用层判断。
"""

from django.db import models


class StateTransition(models.Model):
    # 不单独建索引：复合索引 (tenant_id, doc_type, doc_no, occurred_at) 的第一列就是它，
    # 单列索引纯属重复（PostgreSQL 上 db_index 还会额外生成一个 _like 索引）。
    tenant_id = models.CharField(max_length=64, verbose_name="租户")
    doc_type = models.CharField(max_length=16, verbose_name="单据类型")
    doc_no = models.CharField(max_length=64, verbose_name="单号")
    seq = models.PositiveIntegerField(verbose_name="单据内序号")
    from_state = models.CharField(max_length=32, verbose_name="迁移前状态")
    to_state = models.CharField(max_length=32, verbose_name="迁移后状态")
    event = models.CharField(max_length=32, verbose_name="业务事件")
    operator_id = models.CharField(max_length=64, verbose_name="操作人")
    payload_hash = models.CharField(max_length=64, verbose_name="请求指纹")
    # 没有"按时间范围查审计"的入口；保留索引只会拖慢写入、放大体积。
    # 若将来要做时间维度报表，再单独加（并接受它是给报表用的，不是热路径）。
    occurred_at = models.DateTimeField(auto_now_add=True, verbose_name="发生时间")

    class Meta:
        db_table = "core_state_transition"
        verbose_name = "状态迁移审计"
        verbose_name_plural = "状态迁移审计"
        ordering = ["-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "doc_type", "doc_no", "seq"],
                name="uniq_transition_seq_per_doc",
            )
        ]
        indexes = [
            models.Index(fields=["tenant_id", "doc_type", "doc_no", "occurred_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.doc_type}:{self.doc_no} {self.from_state}->{self.to_state} ({self.event})"

class MasterDataChange(models.Model):
    """主数据变更留痕：谁在什么时候把哪个字段从什么改成了什么。

    为什么需要：库位的 `zone_id` / `capacity` / `is_staging` / `empty_label`
    会直接影响上架决策（推荐到哪、能不能放）。被改错时系统不会报错，
    只会安静地按错误策略推荐——而**事后查不出是谁改的**。

    只追加，不提供修改入口。粒度到字段，便于回答"这一格是什么时候变的"。
    """

    tenant_id = models.CharField(max_length=64, db_index=True, verbose_name="租户")
    entity = models.CharField(max_length=32, verbose_name="实体")
    entity_key = models.CharField(max_length=128, db_index=True, verbose_name="实体标识")
    field = models.CharField(max_length=64, verbose_name="字段")
    old_value = models.CharField(max_length=255, null=True, blank=True, verbose_name="原值")
    new_value = models.CharField(max_length=255, null=True, blank=True, verbose_name="新值")
    operator_id = models.CharField(max_length=64, verbose_name="操作人")
    changed_at = models.DateTimeField(auto_now_add=True, db_index=True, verbose_name="变更时间")

    class Meta:
        db_table = "core_master_change"
        ordering = ["-id"]
        verbose_name = "主数据变更"
        verbose_name_plural = "主数据变更"


class OpsLog(models.Model):
    """运维动作留痕：谁在什么时候做了什么（切换/回滚/停旧写/人工修数）。

    为什么需要它：这几类动作**改的不是某个字段，而是系统的运行状态**。
    出问题时最想回答的三个问题是"谁决定的、什么时候、依据是什么"——
    没有这张表，答案只存在于聊天记录里。

    只追加，不提供修改或删除入口。`action` 用白名单而不是自由文本，
    否则半年后会冒出"cutover"、"切换"、"切"三种写法，统计不了。
    """

    ACTION_CHOICES = [
        ("cutover", "切换"),
        ("rollback", "回滚"),
        ("freeze_legacy_write", "停旧表写入"),
        ("manual_fix", "人工修数"),
        ("ai_action", "AI 操作"),
        ("ai_denied", "AI 被拒绝"),
        ("ai_admin", "AI 启停/授权"),
        ("other", "其它"),
    ]

    tenant_id = models.CharField(max_length=64, db_index=True, verbose_name="租户")
    action = models.CharField(max_length=24, choices=ACTION_CHOICES, verbose_name="动作")
    operator_id = models.CharField(max_length=64, verbose_name="操作人")
    note = models.CharField(max_length=255, verbose_name="说明")
    payload = models.JSONField(default=dict, blank=True, verbose_name="附加信息")
    occurred_at = models.DateTimeField(auto_now_add=True, db_index=True,
                                       verbose_name="发生时间")

    class Meta:
        db_table = "core_ops_log"
        verbose_name = "运维动作留痕"
        verbose_name_plural = "运维动作留痕"
        ordering = ["-id"]


class DocNumberSeq(models.Model):
    """每个 (租户, 单据类型) 一条记录，保存当天已分配到的序号。"""

    tenant_id = models.CharField(max_length=64, db_index=True, verbose_name="租户")
    doc_type = models.CharField(max_length=8, verbose_name="单据类型")  # ASN / DN
    day = models.CharField(max_length=8, verbose_name="当前日期 YYYYMMDD")
    last_no = models.IntegerField(default=0, verbose_name="当天已分配到的序号")

    class Meta:
        db_table = "core_doc_number_seq"
        verbose_name = "单号分配"
        verbose_name_plural = "单号分配"
        constraints = [
            models.UniqueConstraint(
                fields=["tenant_id", "doc_type"],
                name="uniq_doc_seq_per_tenant_type",
            )
        ]


class AiAgent(models.Model):
    """AI 操作员：租户内的一个受权身份（不是人，也不是技术账号）。

    为什么要单独一张表：AI 的操作必须能回答"它是谁、谁给的能力、给到哪一步"。
    直接复用 staff 会让"AI"和"人"混在同一个名单里，审计时无法区分。
    """

    tenant_id = models.CharField(max_length=64, db_index=True, verbose_name="租户")
    agent_id = models.CharField(max_length=64, verbose_name="AI 标识")
    name = models.CharField(max_length=64, default="", verbose_name="显示名")
    mode = models.CharField(max_length=16, default="rules", verbose_name="决策方式")
    capabilities = models.JSONField(default=list, blank=True, verbose_name="已授予能力")
    full_access = models.BooleanField(default=False, verbose_name="完全能力")
    approval_mode = models.CharField(
        max_length=16, default="required",
        choices=[("required", "写操作必须审批"), ("none", "免审批（仅留痕）")],
        verbose_name="审批模式",
    )
    enabled = models.BooleanField(default=True, verbose_name="启用")
    created_by = models.CharField(max_length=64, default="", verbose_name="登记人")
    create_time = models.DateTimeField(auto_now_add=True, verbose_name="登记时间")

    class Meta:
        db_table = "core_ai_agent"
        verbose_name = "AI 操作员"
        verbose_name_plural = "AI 操作员"
        constraints = [
            models.UniqueConstraint(fields=["tenant_id", "agent_id"],
                                    name="uniq_ai_agent_per_tenant"),
        ]


class AiApproval(models.Model):
    """写操作的审批单：一个能力 + 一个目标，有有效期，必须人工批。"""

    STATUS = [
        ("pending", "待批"),
        ("approved", "已批准"),
        ("rejected", "已拒绝"),
    ]

    tenant_id = models.CharField(max_length=64, db_index=True, verbose_name="租户")
    agent_id = models.CharField(max_length=64, verbose_name="AI 标识")
    capability = models.CharField(max_length=32, verbose_name="能力")
    target = models.CharField(max_length=64, default="", blank=True,
                              verbose_name="目标（单号/库位等；空=该能力整体）")
    status = models.CharField(max_length=16, choices=STATUS, default="pending",
                              verbose_name="状态")
    requested_by = models.CharField(max_length=64, default="", verbose_name="申请人")
    approved_by = models.CharField(max_length=64, default="", verbose_name="批准人")
    note = models.CharField(max_length=255, default="", blank=True, verbose_name="说明")
    expires_at = models.DateTimeField(null=True, blank=True, verbose_name="有效至")
    create_time = models.DateTimeField(auto_now_add=True, verbose_name="申请时间")

    class Meta:
        db_table = "core_ai_approval"
        verbose_name = "AI 操作审批"
        verbose_name_plural = "AI 操作审批"
        indexes = [
            models.Index(fields=["tenant_id", "agent_id", "capability", "status"],
                         name="ix_ai_approval_lookup"),
        ]
