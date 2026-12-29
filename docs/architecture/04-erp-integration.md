---
layer: L4
status: draft-for-review
date: 2026-12-11
depends_on: ["L1", "L2", "L3"]
---

# L4 集成适配层（ERP / 上游系统）

## 1. 现状

底座**完全没有集成层**：没有适配器接口、没有字段映射、没有重试队列、没有水位、没有回执。
所有数据只能人工导入（Excel）或直接改库。这与"通用商用 WMS"的定位直接冲突——WMS 的价值一半在"和上游说清楚账"。

> 参考：样本（朋友那套）在集成层做了水位、回写队列、字段映射、自愈链，方向是对的；但**无源码**，只可借鉴设计，不可复制实现。

## 2. 架构：端口与适配器 + 事务性出站

```
业务用例（入库/出库/盘点）
        │  同一事务内
        ├─→ 领域写入（L1/L2/L3）
        └─→ outbox_event（待外发）
                    │  异步投递器（独立进程）
                    ▼
              ErpPort (接口)
                    │
        ┌───────────┴───────────┐
   YizhuAdapter            (未来) SapAdapter / KingdeeAdapter
```

**核心约束**：业务事务**绝不**直接调用 ERP。ERP 慢、会挂、会重复；一旦同步调用，WMS 的可用性就被 ERP 绑架。

### 2.0 当前状态：规则层与表已就绪，**业务侧尚未接入**

`domain/outbox.py`（幂等键、退避、状态机）与 `outbox_event` 表、`outbox_status` 命令都已实现，
但业务流水**还没有调用 `integration.services.enqueue`**。

这意味着：现在跑起来不会产生任何外发事件，也不会出错——它是**为对接预留的脚手架**，
不是"已经在用的能力"。

为什么要写明：覆盖率上 `domain/outbox.py` 只有 50%，原因就是没有业务调用方。
不写清楚，后来的人会误以为"集成就绪了"，或者反过来以为这段是死代码可以删掉。
真要接入时，入口只有一处：业务事务内调用 `enqueue(tenant_id, key, payload)`，
与本项目的写账本放在同一个 `transaction.atomic` 里。

### 2.1 `outbox_event`

```sql
CREATE TABLE outbox_event (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL,
    event_type      VARCHAR(32) NOT NULL,   -- receipt.confirmed / issue.shipped / adjust.posted
    aggregate_type  VARCHAR(16) NOT NULL,   -- asn / dn / count
    aggregate_no    VARCHAR(64) NOT NULL,
    payload         JSONB       NOT NULL,   -- 规范化后的业务载荷（非 ERP 字段）
    idempotency_key VARCHAR(160) NOT NULL,
    state           VARCHAR(16) NOT NULL DEFAULT 'PENDING', -- PENDING/SENT/FAILED/DEAD
    attempt         INTEGER     NOT NULL DEFAULT 0,
    next_retry_at   TIMESTAMPTZ NULL,
    last_error      TEXT        NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, idempotency_key)
);
CREATE INDEX ON outbox_event (state, next_retry_at) WHERE state IN ('PENDING','FAILED');
```

- `idempotency_key = sha256(tenant, event_type, aggregate_no, version)`：**同一条业务事实只会产生一个事件**。
- 写入 outbox 与业务写库在**同一事务**——这是 outbox 模式的全部意义：要么都成，要么都不成。

### 2.2 投递器语义

| 项 | 规则 |
|---|---|
| 拉取 | `FOR UPDATE SKIP LOCKED` 取一批（PG 特性），多实例安全 |
| 投递 | 调用适配器；成功 → `SENT`；可重试错误 → `FAILED` + 指数退避（1s→2s→…→上限 10min） |
| 上限 | 重试 20 次或超过 24h → `DEAD`，告警，人工介入，**不自动丢弃** |
| 顺序 | 同一 `aggregate_no` 串行（按 id 排序，失败即阻塞该聚合，不阻塞全局） |
| 幂等 | ERP 侧必须支持按 `idempotency_key` 去重；若 ERP 不支持，则本地维护 `erp_ack` 回执表，重投前先查 |

### 2.3 入站同步（ERP → WMS）

```sql
CREATE TABLE sync_cursor (
    tenant_id     VARCHAR(64) NOT NULL,
    source        VARCHAR(32) NOT NULL,      -- yizhu8
    entity        VARCHAR(32) NOT NULL,      -- material / customer / asn / dn
    watermark     TIMESTAMPTZ NOT NULL DEFAULT '1970-01-01',
    last_run_at   TIMESTAMPTZ NULL,
    PRIMARY KEY (tenant_id, source, entity)
);
```

- 增量拉取以**水位**为准（不用"最后修改时间 > now-1h"这类会丢数据的花招）。
- 水位只在整批成功入库后推进；失败则回滚水位——宁可重复拉，不可漏拉（重复由 upsert 幂等吸收）。
- 主数据（物料/客户/供应商）由 ERP 为**唯一真相源**，WMS 不允许本地改（改则拒绝并提示去 ERP 改），避免双向写冲突。

### 2.4 字段映射

```sql
CREATE TABLE field_mapping (
    tenant_id    VARCHAR(64) NOT NULL,
    source       VARCHAR(32) NOT NULL,
    entity       VARCHAR(32) NOT NULL,
    target_field VARCHAR(64) NOT NULL,       -- 内部规范化字段
    source_field VARCHAR(64) NOT NULL,       -- ERP 字段名/路径
    transform    VARCHAR(32) NULL,           -- date_yyyymmdd / uom_map / trim ...
    required     BOOLEAN NOT NULL DEFAULT false,
    PRIMARY KEY (tenant_id, source, entity, target_field)
);
```

- **内部载荷用规范化模型**（`receipt.confirmed` 里是 sku_code/qty/bin/batch），映射在适配器内完成。这样换 ERP 只改映射，不动领域。
- 必填字段缺失 → 整单进 `DEAD` 并给出**字段级**错误，不做"猜一个默认值"。

## 2.5 实施进度（2026-12-13）

L4 的地基已落地，**不含任何真实 ERP 调用**：入站同步与适配器实现仍待接口文档。

| 项 | 位置 | 状态 |
|---|---|---|
| 规则层（幂等键、退避、判死、串行选取） | `domain/outbox.py` | ✅ 纯 Python，可单测 |
| 外发表 / 水位表 / 字段映射表 | `integration/models.py` | ✅ 迁移 `0001_initial` |
| 登记与投递服务 | `integration/services.py` | ✅ 同事务登记、串行投递、失败分类 |
| 端口抽象 | `integration/ports.py` | ✅ `ErpPort` / `NullPort` |
| 运维入口 | `manage.py outbox_status` | ✅ 积压、投递、复活判死 |
| 易助适配器 | — | ⏸ 待接口文档 |
| 入站同步与水位推进 | `sync_cursor` 表已建 | ⏸ 待实现拉取 |

### 设计里没有明说、实现时必须定的三处

**① `NullPort` 成功返回而不是报错。** 没接 ERP 的租户，事件走完生命周期被标记 `SENT`，
而不是堆成 PENDING。否则接入那天会一次性涌出几百条历史事件，对端与本地都要重跑一遍核对。

**② 幂等键用「长度前缀 + 分隔符」拼接。** 直接 `f"{a}|{b}|{c}"` 会在字段内容含 `|` 时撞键，
实测 `("t1","x|y","A")` 与 `("t1","x","y|A")` 算出同一个哈希——
两个不同事实被当成同一条，后者被静默丢弃。这是测试发现的，不是设计时想到的。

**③ 判死的事件不占串行名额。** 同一单据只放行一条事件（防乱序），但若先占名额再判断 DEAD，
一条坏事件会把该单据后续事件永久卡住。顺序必须是「先排除 DEAD，再占用名额」。

### 判死（DEAD）的语义

`DEAD` 不等于丢弃：数据保留、可查、可复活（`--revive-dead`），只是停止自动重试。
三个触发条件：不可重试的错、超过 20 次、存在超过 24 小时。
只按次数会在"每分钟一次挂三天"时放过，只按时长会在"瞬间大量失败"时误杀，两者都要。

### 尚未验证（如实登记）

- **真实 ERP 的往返行为未验证**：无对方接口文档，适配器未写。上面所有测试证明的是本地
  语义自洽，不能证明与易助 8.0 对得上。
- **入站水位推进未实现**：表结构与语义已定（整批成功才推），代码未写。
- **定时投递未接入**：目前只能手动 `outbox_status --dispatch`，调度器属部署范围。


## 3. 首个适配器（易助 8.0）

- 只实现最小闭环：物料/供应商/客户主数据拉取、入库单回写、出库单回写、盘点调整回写。
- 传输方式、鉴权方式、字段清单需**以对方接口文档为准**，不得凭样本猜测（样本里是 Rust 实现，无源码）。
- 凭据只从环境变量/密钥库读取；**禁止入库、禁止入日志、禁止入仓库**（样本包里就有明文凭据，这是反面教材）。

## 4. 失败模式与对策

| 失败 | 现象 | 对策 |
|---|---|---|
| ERP 停机 | 事件积压 | 积压量告警；恢复后自动补投；不阻塞 WMS 作业 |
| 重复回写 | ERP 出现两张单 | 幂等键 + ERP 去重 + 本地回执表 |
| 乱序 | 先收到"发货"后收到"入库" | 事件带 `aggregate version`，ERP 侧或适配器侧按版本丢弃过期事件 |
| 部分成功 | 单据头成功、明细失败 | 回写以"整单"为原子单位；部分成功视为失败并重投 |
| 字段变更 | ERP 升级改字段 | 映射配置化，改配置不改代码 |
| 对账漂移 | 两边数量不一致 | 每日对账：按单据号 + 行号比对，差异出报表，人工处理 |

## 5. 验收

1. 断开 ERP 30 分钟：WMS 入库/出库全程可用，`outbox_event` 积压但不丢。
2. 恢复后：积压事件全部投递成功，ERP 侧零重复单。
3. 同一事件重复投递 10 次：ERP 侧仅 1 张单。
4. 乱序投递：旧版本事件被丢弃，最终状态正确。
5. 主数据增量：删掉水位重跑，结果幂等（数量不翻倍）。
6. 对账：连续 7 天，WMS 与 ERP 单据数、数量差异为 0。

## 6. 待你确认

1. 对接对象是否只有易助 8.0，还是需要同时支持多家（决定映射配置的投入）。
2. 主数据真相源：物料/客户/供应商是否由 ERP 单向主导（推荐：是）。
3. 回写粒度：按单据整单回写，还是按行回写（推荐整单，事务边界清晰）。
4. 是否需要实时回写（秒级），还是准实时（分钟级）即可（多数制造业场景分钟级足够，成本低一个量级）。
