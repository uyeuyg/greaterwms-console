---
layer: L2
status: draft-for-review
date: 2026-12-11
depends_on: ["L1"]
---

# L2 库存分账层

## 1. 现状（证据）

| 事实 | 证据 | 含义 |
|---|---|---|
| 无事务 | `transaction.atomic` 全仓 0 次 | 一次上架写 4 张表，中途失败留半截 |
| 无行锁 | `select_for_update` 全仓 0 次 | 并发丢失更新 |
| 读-改-写 | `asn/views.py:843-855`、`dn/views.py:1673-1790` | `x.field = x.field + n; x.save()`，非原子 |
| 负数截断 | `asn/views.py:540-541`、`600-601` 等 | 账错被抹平，差异无声 |
| 无仓库维度 | `stock/models.py:3-24` 无 warehouse 字段 | 事实单仓 |
| "事务码"非唯一 | `asn/views.py:856` `t_code = Md5.md5(goods_code)` | 同一 SKU 每次入库码相同，无法追溯 |

**关键认识**：`StockListModel` 的 15 个字段不是冗余——它们是**生命周期分桶**（asn → pre_load → pre_sort → sorted → onhand，以及 ordered → pick → picked → dn）。
真正的问题是：
1. 分桶靠"字段加减"，没有一笔笔移动记录，错了无法回溯；
2. 物理库存与**预占**混在同一组字段里，语义纠缠；
3. 没有任何并发保护。

## 2. 目标模型：移动流水 + 余额投影（+ 预占独立）

### 2.1 三张表

**① `stock_move`（只追加，不可改不可删）**

```sql
CREATE TABLE stock_move (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64)  NOT NULL,
    warehouse_id    BIGINT       NOT NULL,
    bin_id          BIGINT       NOT NULL,       -- 物理位置；在途/暂存用虚拟库位
    sku_id          BIGINT       NOT NULL,
    batch_id        BIGINT       NULL,           -- L3 引入；无批次行业为 NULL
    from_bin_id     BIGINT       NOT NULL,       -- 出方库位
    from_quality    VARCHAR(16)  NOT NULL,       -- 出方质量状态 GOOD/QC/REJECT
    from_business   VARCHAR(16)  NOT NULL,       -- 出方锁定状态 FREE/HOLD/LOCKED
    to_bin_id       BIGINT       NOT NULL,       -- 进方库位
    to_quality      VARCHAR(16)  NOT NULL,
    to_business     VARCHAR(16)  NOT NULL,
    qty             BIGINT       NOT NULL CHECK (qty > 0),
    from_balance_after BIGINT    NULL,           -- 出方变动后结余（链式校验用）
    to_balance_after   BIGINT    NULL,           -- 进方变动后结余
    ref_type        VARCHAR(16)  NOT NULL,       -- asn/dn/move/count/adjust
    ref_no          VARCHAR(64)  NOT NULL,
    ref_line_no     INTEGER      NOT NULL,
    idempotency_key VARCHAR(128) NOT NULL,
    operator_id     VARCHAR(64)  NOT NULL,
    reason_code     VARCHAR(32)  NULL,           -- 盘点差异/报损/调整必须给原因
    occurred_at     TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, idempotency_key)
);
CREATE INDEX ON stock_move (tenant_id, warehouse_id, sku_id, occurred_at DESC);
CREATE INDEX ON stock_move (ref_type, ref_no);
```

**"桶"的物理含义**：逻辑上我们说"从可用桶进质检桶"，落地时桶 = **(库位, 质量状态, 锁定状态) 三元组**。
位置本身就是桶的一部分，所以不另设 `bucket` 列——否则会出现"库位说是 A 区、桶字段说是 B 区"的双重真相。

**为什么是"桶转移"而不是"带符号的增减"**：
- 一条流水必须写出"从哪个桶出、进哪个桶、多少"，**出=进**，单笔内部就守恒；
- 这样"扣了可用忘加预占"在物理上无法只做一半；
- 也不会出现"多行处理时中间态为负"——负数不该存在，因为不存在单边扣减。
- 两侧结余（`from_balance_after` / `to_balance_after`）让流水链自洽：上一笔结余 + 本笔 = 本笔结余，缺记/改记都能被夹出来。

> 参考：库存状态从表化与"变动量+变动后结余"的流水设计，见 SAP EWM Quant/Stock Type 机制与业内账本实践（`docs/notes/stock-status-allocation-putaway.md`）。
> 落地实现：`inventory/models.py`、`inventory/services/transfers.py`（含幂等与条件扣减）。

- `idempotency_key` 唯一约束 = 幂等的**唯一**保证点（不是靠应用层 if 判断）。
- `bin_id` 必填，禁止"只有 SKU 没有位置"的库存——这是现有模型最深的坑（`StockListModel` 就是这种）。

**② `stock_balance`（投影，唯一键即库存身份）**

```sql
CREATE TABLE stock_balance (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     VARCHAR(64) NOT NULL,
    warehouse_id  BIGINT      NOT NULL,
    bin_id        BIGINT      NOT NULL,
    sku_id        BIGINT      NOT NULL,
    batch_id      BIGINT      NULL,
    quality_state VARCHAR(16) NOT NULL,     -- GOOD / QC / REJECT（质量维度）
    business_state VARCHAR(16) NOT NULL,    -- FREE / HOLD / LOCKED（业务锁定维度）
    qty           BIGINT      NOT NULL DEFAULT 0,
    version       BIGINT      NOT NULL DEFAULT 0,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, warehouse_id, bin_id, sku_id, batch_id, quality_state, business_state),
    CHECK (qty >= 0)
);
```

状态拆成「质量 × 业务」两列，而不是一个 `stock_status` 混装：
- 质量（合格/待检/不合格）与业务锁定（自由/冻结/锁定）是**正交**的两件事，混成一个枚举会组合爆炸，且"冻结一个不合格批次"这种合法状态无处表达；
- 位置维度不额外加列，用 `bin_id` 表达（在途、暂存用虚拟库位）；
- 可用量不落列，查询时强制带 `quality_state='GOOD' AND business_state='FREE'` 推导出来——冻结与待检天然消失，不需要任何减法。

**③ `stock_allocation`（预占，按单据行，不参与物理库存）**

```sql
CREATE TABLE stock_allocation (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     VARCHAR(64) NOT NULL,
    doc_type      VARCHAR(8)  NOT NULL,     -- dn
    doc_no        VARCHAR(64) NOT NULL,
    line_no       INTEGER     NOT NULL,
    warehouse_id  BIGINT      NOT NULL,
    sku_id        BIGINT      NOT NULL,
    batch_id      BIGINT      NULL,
    bin_id        BIGINT      NULL,         -- 未指定库位时为 NULL（软分配）
    qty_allocated BIGINT      NOT NULL,
    qty_picked    BIGINT      NOT NULL DEFAULT 0,
    state         VARCHAR(16) NOT NULL,     -- allocated/picking/picked/released
    UNIQUE (tenant_id, doc_type, doc_no, line_no)
);
```

**为什么必须拆开**：`can_order_stock`、`ordered_stock`、`pick_stock`、`back_order_stock` 是把"物理库存"和"对客户的承诺"塞进一张表。物理库存要按库位/批次管，承诺要按单据管；混在一起，任何一方改动都会污染另一方——这正是现有代码里 `dn/views.py` 出现 6 层 if/else 的根因。

### 2.2 旧 15 字段 → 新模型映射

| 旧字段 | 新归属 |
|---|---|
| `asn_stock` / `pre_load_stock` / `pre_sort_stock` / `sorted_stock` | 虚拟库位（`ASN_BUFFER` / `STAGING` / `SORT_AREA`）× `stock_status=GOODS` 的 `stock_balance` |
| `onhand_stock` | 各实物库位 `stock_balance` 之和 |
| `can_order_stock` | `onhand - hold - inspect - damage - Σallocation`（**计算值，不落表**） |
| `hold_stock` / `inspect_stock` / `damage_stock` | 同库位、不同 `stock_status` 的 `stock_balance` |
| `ordered_stock` / `pick_stock` / `picked_stock` | `stock_allocation` 的状态聚合 |
| `dn_stock` | `stock_allocation` 中 `state=allocated` 之和 |
| `back_order_stock` | 欠货单独立表（`shortage`），不作为库存 |

**原则**：能算出来的，不存。存了就一定会不一致。

## 3. 并发正确性（本层的核心）

### 3.1 唯一写入口

```python
def apply(self, transfers: list[Transfer]) -> None:
    with transaction.atomic():                      # 一个业务用例一个事务
        for t in sorted_by_bucket(transfers):       # 固定顺序，避免死锁
            self._append_move(t)                    # 唯一约束挡重复
            self._move_bucket(t)                    # 出桶减、进桶加，成对原子
```

`_move_bucket` 是两条条件更新，配对执行；出桶那条带"够扣"条件，扣不动就整笔失败：

```sql
-- 出桶：只有余额足够才会命中
UPDATE stock_balance
   SET qty = qty - %(qty)s, version = version + 1, updated_at = now()
 WHERE tenant_id=%s AND warehouse_id=%s AND bin_id=%s AND sku_id=%s
   AND batch_id IS NOT DISTINCT FROM %s AND bucket=%(from)s
   AND qty >= %(qty)s;

-- 进桶：不存在则建行（upsert）
INSERT INTO stock_balance (..., bucket, qty) VALUES (..., %(to)s, %(qty)s)
ON CONFLICT (tenant_id, warehouse_id, bin_id, sku_id, batch_id, bucket)
DO UPDATE SET qty = stock_balance.qty + %(qty)s,
              version = stock_balance.version + 1,
              updated_at = now();
```

- 出桶更新影响行数必须为 1，否则抛 `PreconditionFailed`（库存不足），不会出现"扣成负数"。
- **不需要** `select_for_update`：条件更新本身是原子的，且不会长事务持锁。
- `sorted_by_bucket` 固定顺序（按 tenant/warehouse/bin/sku/batch/bucket 排序）防死锁。
- `CHECK (qty >= 0)` 仍保留，但它已不是"救命闸"而是"不变量断言"——正常情况下永远不会被触发。

> **修订记录（2026-12-12）**：本节原设计用"带符号的 qty_delta + 事务末统一校验非负"，
> 与 `CHECK (qty >= 0)` 不可延迟存在冲突（多行处理时可能出现中间态负值）。
> 改为桶转移模型后该矛盾消失：单笔流水内部守恒，不存在单边扣减。

### 3.2 为什么不用"只追加、不更新余额"

纯事件溯源（每次查询重放流水）在 WMS 里不现实：单据查询会扫几十万行。折中是**流水 + 投影**，投影可重算，重算结果必须与在线值一致——这就是对账。

## 4. 对账与自愈

- `recalculate_balance(dt_range)`：按流水重算，产出差异集（不直接覆盖线上数据）。
- 每日 02:00 跑一次全量对账；差异 > 0 即告警，且**禁止自动覆盖**（先查因，再修）。
- `stock_move` 与 `core_state_transition` 通过 `(ref_type, ref_no)` 关联，可回答"这笔数量变动对应哪次状态迁移"。

## 5. 迁移路径（不停服）

| 阶段 | 写 | 读 | 判据 |
|---|---|---|---|
| P0 建表 | 旧字段照写，新表不写 | 旧 | 空跑一周，表结构稳定 |
| P1 双写 | 旧逻辑不变 + 追加 `stock_move` | 旧 | 流水条数 = 业务动作数 |
| P2 影子投影 | 由流水算余额，与旧 15 字段比对 | 旧 | 差异行 = 0 连续 3 天 |
| P3 切读 | 新表为准 | **新** | 页面数字与 P2 一致 |
| P4 停旧写 | 只写新表，旧字段由投影回填维持前端 | 新 | 旧字段仅作兼容视图 |
| P5 删字段 | — | 新 | 一个版本周期后执行 |

P2 是唯一能证明"改造正确"的关口，必须跑满 3 天，不许跳。

## 6. 验收

1. **并发**：20 线程 × 50 次，每次入库 1 件 → `stock_balance.qty` = 1000，`stock_move` = 1000 条。现有代码预期 < 1000（丢失更新），改造后必须精确 1000。
2. **幂等**：同一 `idempotency_key` 提交 10 次 → 流水 1 条、余额只加 1 次。
3. **对账**：`recalculate_balance()` 与在线值全表比对，差异 0 行。
4. **不变量**：任意 `(库位, SKU, 批次)` 的 `onhand = GOODS + HOLD + INSPECT + DAMAGE`。
5. **可追溯**：任取一笔库存，能列出其全部移动历史（含来源单据与操作人）。

## 7. 待你确认

1. 虚拟库位（`ASN_BUFFER/STAGING/SORT_AREA`）是否作为正式 `bin` 记录（推荐：是，可被盘点排除）。
2. `can_order_stock` 改为实时计算后，前端列表性能是否可接受（需按 SKU 聚合，建议加物化视图或缓存；先测量再优化）。
3. 是否允许负库存（欠货）：建议不允许，欠货单独立记账。

## 8. 实施进度（2026-12-12）

| 项 | 状态 | 说明 |
|---|---|---|
| `inventory` 应用（`stock_balance` / `stock_move`） | ✅ | 迁移已生成并应用；唯一键、CHECK 约束到位 |
| `transfer()` 唯一写入口 | ✅ | 幂等键占位 → 条件扣减 → 增方 upsert → 双侧结余回填 |
| 测试 | ✅ 9 项 | 含守恒、幂等、归零保留行、跨租户隔离 |
| 变异检验 | ✅ | 去掉 `qty__gte` 守卫后测试转红，恢复后全绿 |
| 上架策略链 `domain/putaway.py` | ✅ | 有序步骤 + 首个通过；16 项测试；两项变异检验通过（破坏合并优先 / 确定性排序均转红） |
| `movetobin` 接线 | ✅ | 单行/批量合并为一条路径，账本转移 + 旧字段双写；自动推荐入口仍待做 |
| 旧 15 字段影子投影 | ⏳ | 待做：由新账本回填 `stocklist`，双跑对账 |
| 每日对账任务 | ⏳ | 待做：重算 vs 在线值，差异只告警不自动覆盖 |

### 上架链的数据缺口（现有 `binset` 不够用）

| 策略所需 | `binset` 现有字段 | 结论 |
|---|---|---|
| 库区层级 `zone_id` | 无（库位扁平） | 无法做「本区优先」，只能退到任意兼容空位 |
| 容量 `capacity` | 无（只有 `bin_size` 字符串） | 容量一律「未知」，按可容纳处理并在 reasons 告警 |
| 拣货面标记 `is_pick_face` | 无 | 「直达拣货面」这一步当前永远不命中 |
| 距离/优先级 `distance_rank` | 无 | 排序退化为 bin_id：确定，但不是最优 |
| 越库暂存 `is_staging` | 无（`bin_property` 仅 Normal/Damage/Inspection/Holding） | 「越库」需先定义暂存库位 |

**处理原则**：缺数据时**跳过该步骤并记录原因**，不猜默认值。
补齐这些字段属于库位主数据改造，应作为独立小阶段，改完再把第 1/2 步打开。

### 库位主数据小阶段（2026-12-12，已落地）

`binset` 新增 5 个字段（全部可空或有安全默认，**存量数据零迁移成本**）：

| 字段 | 类型 | 默认 | 语义 |
|---|---|---|---|
| `zone_id` | BIGINT NULL | NULL | 库区；空=未分区，不做本区优先 |
| `capacity` | BIGINT NULL | NULL | 容量（基本单位）；**NULL=未知，不据此拒绝上架**（不是 0） |
| `is_pick_face` | BOOL | False | 拣货面（补货直达位） |
| `is_staging` | BOOL | False | 越库/暂存位 |
| `distance_rank` | INT | 0 | 越小越近；同值按 `bin_name` 兜底排序 |

**属性映射（不猜）**：

| `bin_property` | 质量 | 锁定 |
|---|---|---|
| Normal | GOOD | FREE |
| Inspection | QC | HOLD |
| Holding | GOOD | HOLD |
| Damage | REJECT | HOLD |
| 其他/未知 | GOOD | **HOLD**（保守：宁可少放，不把可售货放进未知区域） |

**空位判断以账本为准**，不读 `binset.empty_label`——那个字段由旧代码维护，漏改一处就会撒谎。

适配层：`inventory/services/putaway.py::suggest_putaway()`，把库位 + 账本装配成候选集，交给 `domain/putaway.py` 决策。
测试：`inventory/tests/test_putaway_suggest.py`（12 项，含"旧 label 说空但账本有货"的用例）。

### 投影与对账（2026-12-12，已落地，只读）

`inventory/services/projection.py`：**只计算、不写库**。用途是在切换写入之前，先能回答
「按账本算，旧字段应该是多少」以及「差在哪个 SKU 的哪个桶」。

| 账本 (质量, 锁定) | 旧字段 |
|---|---|
| (GOOD, FREE) | `can_order_stock` |
| (GOOD, HOLD) | `hold_stock` |
| (QC, HOLD) | `inspect_stock` |
| (REJECT, HOLD) | `damage_stock` |

两条口径：
1. **暂存/越库库位（`is_staging=True`）不计入在库**——货还没上架，不能算可用。
2. 账本里的 `sku_id` 通过 `goods.id` 映射到 `goods_code`；映射不到的要在返回值里单独报出，
   **不许静默丢弃**（静默丢弃会让对账"看起来全对"）。

测试 8 项：口径映射、暂存排除、未知 SKU 上报、差异定位到字段、账本有而旧表无的场景。
变异检验：去掉暂存过滤后 2 项转红，恢复后全绿。

### 外部来源与期初结转（2026-12-12，已落地）

**账本必须能表达「货从哪来」**：`Transfer` 允许一端为空，表示与外部交换。
- `src=None`：期初结转、盘盈、退货入库（只有进）；
- `dst=None`：出库交付、报废、盘亏（只有出）；
- 两端都空 → 拒绝；DB 侧有 `ck_stock_move_has_a_side` 兜底。

**期初结转映射**（`inventory/services/opening.py`，幂等，可重复执行）：

| 旧来源 | 去向 | 是否计入在库 |
|---|---|---|
| `stocklist.sorted_stock` / `pre_sort` / `pre_load` / `asn` | 对应**暂存虚拟库位**（`__STAGE_*__`，`is_staging=True`） | 否 |
| `stockbin` 逐库位明细 | **真实库位**，状态按 `bin_property` 映射 | 是 |
| `ordered/pick/picked/dn/back_order` | **不结转** | — |

**为什么承诺类桶不结转**：它们不是库存，是对客户的占用与承诺，属于分配模型。
把承诺混进库存账本会造成重复计数——同一批货既算"在库"又算"已分配"。

幂等键：`opening:{tenant}:{field}:{goods_code}` 与 `opening:{tenant}:stockbin:{id}`。
重跑只统计"已存在"，不会二次入库。

### 上架双写（2026-12-12，服务层已落地）

`asn/services/putaway.py::putaway_lines()`：**账本为准，旧字段同事务维护**。

| 步骤 | 内容 |
|---|---|
| 1 | 账本转移：`__STAGE_SORTED__`（暂存）→ 目标库位，目标状态由 `bin_property` 决定 |
| 2 | 旧计数投影：`sorted_stock -= qty`、`onhand_stock += qty`、对应桶 `+= qty` |
| 3 | 旧明细：新建 `stockbin` 行、写 `qtychangerecorder`、更新当天 `cyclecount` |
| 4 | 明细推进：`sorted_qty += qty`；本次刚好上完 → 明细状态 5 |

与旧实现的差异（有意）：
1. 超量上架 → **422**（旧为 500 "Move Qty must < Actual Arrive Qty"）；
2. 暂存库位不存在 → 明确报错，不再把 `sorted_stock` 减成负数；
3. 每次移动都有账本流水，可回答"这批货从哪来到哪去"。

幂等键含 `asn_code + detail_id + 已上架数量 + 本次数量 + 库位`：
同一状态下重复提交被识别为重复，不会二次上架。
测试 9 项（全量上架、分批、超量回滚、损坏位、暂存缺失、未知明细、非正数量、库位非空标记、日盘累计）；
变异检验：把 `onhand_stock += qty` 改成 `+ 0` 后测试转红，恢复后全绿。

### 每日对账任务（2026-12-12，已落地）

```
python manage.py reconcile_inventory                 # 报告差异
python manage.py reconcile_inventory --fail-on-diff   # 有差异则非零退出（供 cron 告警）
python manage.py reconcile_inventory --tenant t1 --json
```

两层核对：

| 层 | 比对对象 | 能定位到什么 |
|---|---|---|
| 单头计数 | 账本按桶汇总 vs `stocklist` 的 can_order/hold/inspect/damage | 哪个 SKU 的哪个桶不一致 |
| 库位明细 | 账本按库位汇总 vs `stockbin` 明细之和 | **哪个库位**、哪个 SKU 不一致 |

**只报告，不自动修**：自动覆盖会把「账本错了」和「旧字段错了」两类完全不同的故障
抹成同一个结果，事后无法追查是谁错了。差异需要人判，或按既定修复流程处理。

退出码语义：`--fail-on-diff` 时只要有差异就非零退出——否则告警任务永远成功，等于没有告警。

#### 自动推荐入口（2026-12-12）

`bin_name` 缺省时走策略链，指定时仍按指定库位执行（旧路径不变）。

**必须逐行决策、逐行执行**：若先算完全部推荐再执行，每一行看到的都是"所有库位都空"，
不同 SKU 会被挤进同一个库位。此处曾写错，`test_auto_assigns_two_skus_to_different_bins` 钉住。

三条约束：
1. 任一行无可用库位 → **整单 422**，不做"部分上架"（部分上架会让现场与账面都难以解释）；
2. 暂存/越库位（`is_staging=True`）不作为常规上架终点——它是起点，否则等于原地搬运；
3. 响应增加 `assignment` 字段，返回每行实际落到哪个库位（前端可忽略，不影响旧客户端）。

示例：

```json
{"detail": "success", "assignment": [{"goods_code": "G1", "bin_name": "A-01"}]}
```

### 影子期脚手架（2026-12-12）

切换读取之前必须先"并行跑一段、用证据说话"。三件事：

1. **对账留档**：`reconcile_inventory --record` 把每次结果写入 `inventory_reconcile_run`
   （租户、差异数、明细 JSON、时间）。只打印到 stdout 无法回看，也无法证明当时的状态。
2. **按日判据**：`shadow_report --days 7 --require-clean-streak 3`
   输出每日差异，并给出 `READY_FOR_CUTOVER` / `NOT_READY`。
3. **判据语义（重要）**：只看**从今天往回连续零差异的天数**；缺记录会打断连续，
   但不单独否决——否则刚接入影子期时永远不可能达标。

| 概念 | 定义 |
|---|---|
| 当日差异 | 当天所有对账快照的 `diff_count` 之和 |
| 连续零差异 | 从今天起往前逐日 0 差异，遇到有差异或缺记录即中断 |
| 达标 | 连续零差异 ≥ `--require-clean-streak`（默认 3） |

**这是建议，不是自动放行**：命令只给结论，切换动作仍需人确认并留记录。

### 预占（分配）模型（2026-12-12）

出库的第一步不是扣库存，而是**承诺**。承诺与实物位移必须分开记。

| 概念 | 落点 | 是否改库存余额 |
|---|---|---|
| 预占（软/硬分配） | `stock_allocation` | **否** |
| 拣货、发运 | `stock_move`（桶转移） | 是 |

**可用量是推导出来的**：

```
可用 = Σ(合格可用余额，且库位非暂存) - Σ(活跃预占 open/allocated/picked)
```

不把预占做成"把货移到冻结桶"，因为那样账面少了货、货架上没动，盘点必然打架。

**生命周期**（只前进，不回退）：

```
open → allocated → picked → shipped
                    ↘ released（取消/改期/短拣）
```

`shipped` 与 `released` 不再占用可用量。

**已落地的接口**：`inventory/services/allocation.py`
- `reserve()`：按单据行预占，超量或重复行直接 422；
- `release()`：撤销承诺，库存余额不动，只恢复可用量；
- `available_for()`：可承诺量，供下单校验使用。

**并发预占（2026-12-13 已修并验证）**

原实现"读可用量 → 判断 → 写入"没有锁，两个请求同时读到"可用 10"再各写 10 会双双成功。

修法：新增 `stock_lock` 表，每个 (租户, SKU) 恒有一行，预占时 `SELECT ... FOR UPDATE` 锁它。
为什么用独立表而不是锁余额行：**零库存时余额行可能不存在，锁不住**；锁行恒存在。

验证（**在 PostgreSQL 14 上实跑，不是 SQLite**）：

| 场景 | 结果 |
|---|---|
| 两线程各要 8 件、库存 10 件 | 一笔成功、一笔 422；只剩 1 条预占 |
| 去掉整段 `lock_sku` 调用（变异检验） | **失败** —— 复现超卖（两笔都成功） |
| 只去掉 `FOR UPDATE`、保留 `get_or_create` | **仍通过** |

#### 2026-12-13 复核：真正起作用的是哪一环

上表第三行是这次才测出来的。此前文档写"去掉锁后失败"，容易被读成
"`FOR UPDATE` 是救命的那一环"，但实测不是：

- 真正让并发串行化的是 **`get_or_create` 建锁行 + 外层 `transaction.atomic`**；
  本项目的 `reserve()` 外层已有事务，`get_or_create` 的写入会取得行级排他，
  后到的事务因此被挡住。
- `FOR UPDATE` 在这里是**冗余的加固**（换个调用路径、或去掉外层事务时它会变成必需），
  单去掉它测不出价值。

因此"只去掉 `FOR UPDATE` 看它是否转红"**不足以**证明锁的意义；
变异检验必须整段去掉 `lock_sku`。这条已写成脚本断言，不再靠记性。

#### 跳过条件的修正

原实现用 `skipUnless(WMS_PG_DSN)`，只读环境变量、不看真实引擎，导致两种错误：
在 SQLite 上只要设了变量就跑（结论无效），在 PostgreSQL 上用其他方式切库时反而被跳过
（最关键的安全断言从未执行）。已改为按 `connection.vendor == "postgresql"` 判断。

一键验收：`scripts/verify_concurrency.sh`，四条断言（PG 上执行且通过 / 去锁必红 /
转移改非原子必红 / SQLite 必跳过），退出码非 0 即有不成立项。

#### 库存转移的并发验证（2026-12-13 补）

`transfer()` 的正确性此前**只被顺序测试覆盖**（`test_transfers.py` 9 项全部是顺序场景）。
顺序场景下即使实现是"读-判-写"，测试也照样通过——因为根本没有并发。

补测（`inventory/tests/test_transfers_concurrency.py`，5 项，仅 PG 执行）：

| 断言 | 内容 |
|---|---|
| 不超扣 | 10 件、两人各扣 8 → 只能成一笔，余额余 2，目标得 8 |
| 不漏扣 | 5 件、三人各扣 5 → 恰好成一笔，且"扣掉的 = 收到的" |
| 守恒 | 4 笔并发各移 10 → 总量恒为 100，只变分布 |
| 顺序语义 | 扣不动整笔失败，不留半截数据、不凭空建目标行 |
| upsert | 目标行不存在时建行，不静默丢货 |

**变异检验（关键）**：把条件扣减换成"读出来 → sleep → 写回去"，三项并发用例全部转红，
并复现了教科书症状：总量从 100 变成 130（丢失更新 30 件）、三人同扣 5 件全部成功。
这证明这些用例**确实在测原子性**，而不是恰好没并发起来。

结论：`filter(qty__gte=n).update(qty=F(qty)-n)` 这一条**是防超扣的唯一支点**，
不是"顺手写成这样"。改动它必须同时改测试，否则会静默失去保护。

### 对账第三层：预占不得超卖（2026-12-12）

#### 补记（2026-12-13）：双向转移的两个结构性缺陷

**① 反向移库必死锁（已修）**

`move_bin_stock()` 原实现"先锁源库位、再锁目标库位"。A→B 与 B→A 并发时加锁顺序相反，
形成 AB-BA 环。实测 PG14：8 线程死锁被中止 **7 次**、连续 5 轮一致、
最小复现只需 **2 个线程**——结构缺陷，不是概率。

修法：一次按 `(库位名, id)` 排序锁定两侧全部相关行，再从结果取源/目标行；
`transfers._apply_ordered()` 同步按 `StockBalance.id` 升序执行两次写。
**注意**：只把"先源后目标"换成"先目标后源"无效，那只是把死锁方向反过来。

**② 无批次库存的唯一约束失效（已修，影响更大）**

PG 认为 NULL 互不相等，`UNIQUE(..., batch_id, ...)` 在 `batch_id IS NULL` 时形同虚设。
最小实验：同一业务键连插 3 次全部成功。业务后果是并发入库同一空库位时建出多行，
而 `available_qty()` 只取第一行——账面 4 行各 10 件、系统认为只有 10 件。

修法：`StockBalance.save()` 与 `transfers._key()` 把 `None` 归一为 `NO_BATCH = 0`
（放模型层以兜住所有写入入口）；迁移 `0006` 处理存量。
**迁移顺序**：必须"合并重复 → 并入既有 0 行 → 归一剩余"，直接 `update(batch_id=0)`
会立刻撞唯一约束并中断整个迁移。

**③ 一个认知纠正**：双边转移的原子性并非只靠条件更新。
`_apply_ordered` 先 SELECT 出 id 再在同一事务 UPDATE，两线程在 UPDATE 同一行时
已被行锁串行化。因此只把 `_decrement` 改成"先读再写"**不会**丢更新，
必须同时破坏排序与原子性。两者耦合，不能分开声称。


不变量：**未拣出的预占（open/allocated）≤ 账面可用量（非暂存库位的合格可用）**。

| 层 | 能发现什么 | 发现不了什么 |
|---|---|---|
| 单头计数 | 桶汇总与账本不符 | 预占是否超卖 |
| 库位明细 | 哪个库位对不上 | 同上 |
| **预占** | **承诺量超过可用量（超卖）** | 实物是否真在货架上 |

为什么单独一层：预占错了**不会立刻让盘点不平**，只会让"还能卖多少"算错。
等客户下单发不出货才发现，已经晚了一步。

`reconcile_inventory` 输出新增 `allocation_diffs`，含 `active / available / over` 三项。
测试 6 项：一致为空、超卖检出并给出超出量、已拣不计、已发运不计、暂存位不可用、命令输出计入总数。

### 上架策略演练（2026-12-12）

`inventory/tests/test_putaway_drill.py`：11 项用例，用一组接近现场的库位
（拣货面 / 本区空位 / 窄容量位 / 外区空位 / 冻结位 / 待检位 / 暂存位）验证策略链。

**做法**：先固定基线（禁用拣货面），每个用例只改一个变量。
失败因此必然指向那条规则，而不是"某个没注意到的库位抢了先"。

#### 演练抓到的真缺陷

**第 5 步"任意兼容空位"没有校验容量**：它只判断 `empty`，不看 `capacity`，
于是会把货推荐到容量为 0 的库位（实测指向了一个已停用的拣货面）。
已补容量校验，并保留"容量未知按可容纳处理"的既有语义。

#### 覆盖的规则

| 规则 | 用例 |
|---|---|
| 拣货面优先（容量够） | `test_pick_face_first_when_capacity_allows` |
| 拣货面容量不足则退让 | `test_pick_face_skipped_when_capacity_insufficient` |
| 同 SKU 合并优先于开新位 | `test_merge_same_sku_before_new_bin` |
| 不同 SKU 不混位 | `test_different_sku_does_not_merge` |
| 距离近者优先 | `test_nearest_empty_wins` |
| 指定区域亲和 | `test_zone_affinity` |
| 冻结/待检位不作终点 | `test_frozen_and_inspection_bins_never_chosen` |
| 暂存位不作终点 | `test_staging_never_selected` |
| 无处可放必须报原因 | `test_all_full_falls_back_to_manual_with_reason` |
| 容量上限 | `test_capacity_limit_respected` |
| 同输入同结果 | `test_deterministic` |

## 过渡期：旧计数器写入口清单（2026-12-13）

账本上线是渐进的，旧计数（`stocklist` 各字段）在一段时间内仍会被写。为了让这段过渡可控：

### 规则

1. 新代码**不得**在视图里直接 `stocklist.objects.filter(...).update(...)`；
2. 统一走 `stock/services/counters.py::adjust_counters()`：缺行会创建、结果为负直接报错、字段白名单；
3. 每个动作只有一个写入点（服务层），视图只做参数解析与状态机调用。

为什么立这条规则：视图里直接写的三种典型翻车是
**行不存在 → `AttributeError`（对外是 500）**、**减过头 → 负数入库**、**字段名写错 → 静默改错列**。

### 已收口

| 动作 | 位置 |
|---|---|
| 上架 | `asn/services/putaway.py` |
| 分拣 | `asn/services/sorting.py` |
| 下达 | `dn/services/release.py` |
| 分配 | `dn/services/picking.py` |
| 拣货确认 | `dn/services/picking_done.py` |
| 发运 | `dn/services/dispatch.py` |
| 签收 | `dn/services/receipt.py` |
| 取消 | `dn/services/cancel.py` |
| ASN 删除预订单 | `asn/views.py` → `adjust_counters` |
| ASN 明细新增/编辑 | `asn/views.py::AsnDetailViewSet` → `adjust_counters` |
| DN 明细新增/编辑 | `dn/views.py::DnDetailViewSet` → `adjust_counters` |
| DN 删除预订单 | `dn/views.py::DnListViewSet.destroy` → `adjust_counters` |
| DN 欠货明细删除 | `dn/views.py::DnDetailViewSet.destroy` → `adjust_counters` |

### 待收口（按风险排序）

| 位置 | 动作 | 风险 | 说明 |
|---|---|---|---|
| `dn/views.py` 改单（`back_order_label`） | 欠货单改量 | **高** | 涉及 `back_order_stock` 绝对赋值（N2），须先定口径 |
| `stock/views.py` | 库存行维护 | 中 | 后台直接改计数，缺审计 |

截至 2026-12-13：`asn/views.py` 与 `dn/views.py` 已无直接写 `stocklist` 的语句
（`grep -c "stocklist.objects" dn/views.py` 为 0），剩余两处如上。

高风险那条（改单）留到 N2 口径确认后再动，不在过渡期顺手改。

### 库内移库：先抽纯函数（2026-12-13）

`stock/services/bin_move.py::plan_bucket_move()`：按「原属性 × 目标属性」算出各桶增量。

| 属性 | 对应计数 |
|---|---|
| Normal | `can_order_stock` |
| Inspection | `inspect_stock` |
| Holding | `hold_stock` |
| Damage | `damage_stock` |

三条不变量（有测试）：

1. 增量代数和恒为 0 —— 移库不改变总在库；
2. 同属性移动无变化 —— 旧实现按分支写，容易同属性时扣两次；
3. 未知属性、非正数量直接拒绝。

16 种组合**穷举**验证，而不是挑几个例子：旧实现正是"按组合写分支"，漏一份不会有人发现。

**视图尚未接线**（`stock/views.py` 的移库仍是原实现）。原因：那里除了桶变化，还同时改
`stockbin.goods_qty`（用 `goods_qty - pick_qty - move_qty` 的算式）与库位 `empty_label`，
且无事务。接线前需要先确认那个算式在 `pick_qty>0` 时的语义——直接换成 `transfer()`
会改变现有行为，不能顺手做。

### 库内移库服务（2026-12-13）

`stock/services/bin_move_service.py::move_bin_stock()`：账本转移 + 旧库位明细 + 属性桶变化。

**语义确认**（逆向自原实现）：`可移动量 = goods_qty - pick_qty`，即"未被拣货任务占用的在库量"；
移库**不改变总在库**，只改变分布与桶。原实现用 `goods_qty - pick_qty - qty > 0` 判断，
相等时失败；本实现允许恰好移完。

与旧实现的四处差异：

| 项 | 旧实现 | 本实现 |
|---|---|---|
| 可移量边界 | 相等即失败 | `>= qty` 允许移完 |
| 目标库位明细 | 总是新建行 | 同库位同商品同属性则合并 |
| 归零行 | 删除全库三项归零行 | 归零保留 |
| 事务/幂等 | 无 | 幂等键必填；事务由调用方组合 |

测试 8 项：同属性移库不改桶、不良转可用改桶、占用中不可移、恰好移完、合并目标行、
同库位拒绝、暂存位作终点拒绝、移空保留零行。

**顺带修掉一个掩盖错误的兜底**：`transfer()` 原来把任何 `IntegrityError` 都当成"幂等重复"回查，
查不到再抛 `DoesNotExist`，把真正的约束冲突藏掉了（本次就踩到：`ref_line_no=None` 违反 NOT NULL，
却报成 DoesNotExist）。现改为只有真的存在同幂等键流水时才复用，否则原样抛出。

#### 移库视图已接线（2026-12-13）

`StockBinViewSet.update` 由 198 行降为 51 行，整段改为循环调用 `move_bin_stock()`。

原实现的两套分支（`res > 0` 与 `res == 0`）行为其实相同，却各写了一遍 3×3 属性组合。

| 项 | 旧实现 | 新实现 |
|---|---|---|
| 事务 | 无（第 3 行失败时前两行已落库） | 整批一个事务 |
| 幂等 | 无 | 取 `X-Request-Id`（或每行 `request_id`）；无则随机键、不去重 |
| 归零行 | 移完删除全库三项归零行 | 归零保留 |
| 目标行 | 总是新建 | 同属性合并 |

**幂等键的来源是这次才定的**：前端一次操作生成一个 `request_id` 随请求带来；
没带就退化为随机键（等价旧行为，不去重）。这比"服务端自动生成"诚实——
自动生成等于没有幂等，却让人以为有。

测试 5 项：批量移库、失败整批回滚、同 request_id 重放不重复扣、缺字段拒绝、空数组拒绝。

### 对账第四层：欠货计数 vs 明细（2026-12-13）

不变量：**`stocklist.back_order_stock` == 未删除欠货明细之和**。

| 层 | 发现什么 | 发现不了什么 |
|---|---|---|
| 单头计数 / 库位明细 / 预占 | 账面与实物、承诺与可用 | 欠货量对不对 |
| **欠货** | **计数漂移**（采购会按错数字订货） | 欠货该不该存在 |

为什么单列一层：欠货计数错了**不会让盘点不平**，只会让采购看到错误的缺口。
它属于"数字看着正常、含义已经错了"，比明显的错更危险。

`reconcile_inventory` 输出新增 `backorder_diffs`（`expected / actual / delta`），计入总数。
发现差异时用 `manage.py recompute_backorder --tenant <t>` 修正（只改旧字段，不动单据与账本）。

测试 5 项：一致为空、漂移检出（含差额符号）、有计数无明细、软删不计、命令输出计入总数。

### 口径修正：`can_order` 要扣预占（2026-12-13，由演示数据实测发现）

单头对账原先把账本 `GOOD/FREE` 余额直接与旧 `can_order_stock` 比较。
但两者语义不同：

- 账本余额 = **实物量**；
- `can_order_stock` = **可下单量**，1→2 下达时已扣掉承诺（预占）。

于是每一张在途出库单都会产生一条假差异（账本 20 vs 旧值 12），影子期的"连续零差异"永远达不成。

修法：比较 `can_order_stock` 时用 `账本 - 活跃预占`（与 `available_for` 同一口径），其余字段仍按实物比。

**这条是被数据打出来的**，不是读代码想出来的：造一份含"已下达未发运"的演示数据，
对账立刻报出这条差异，才暴露出"对账口径与业务量定义不一致"。

### 演示数据与验收（`manage.py seed_demo`）

```bash
python manage.py seed_demo --tenant demo --reset   # 造数（含一处人为漂移）
python manage.py reconcile_inventory --tenant demo # 预期：只报 1 条欠货漂移
```

数据包含：仓库/5 个库位（含冻结、待检、暂存）/2 个商品/期初 20 件 → 上架 → 下达 8 件并生成拣货任务
→ 一张欠货单（明细 3、计数写成 5）。

联合测试断言：单头、库位、预占三层**零差异**，欠货层**恰好一条**。

- 报多了 → 造数错或对账误报（会让人不敢信对账）；
- 报少了 → 某层漏检（等于没有防线）。

重复执行幂等；`--reset` 只清该租户。

### 对账第五层：派生计数（2026-12-13）

此前只对了 4 个物理桶（`can_order/hold/inspect/damage`），另外 4 个字段**从未被校验**：

| 字段 | 推导来源 | 错了会怎样 |
|---|---|---|
| `onhand_stock` | 账本四桶之和 | 可用量算错 |
| `sorted_stock` | `__STAGE_SORTED__` 余额 | 分拣待上架看不见 |
| `picked_stock` | `__PICKED__` 余额 | 已拣未发看不见 |
| `dn_stock` | 预订单（status=1）明细之和 | 预订单占用不准 |

它们共同的特点：错了不会让盘点不平，只会让某个业务判断偏掉。

`reconcile_inventory` 输出新增 `derived_diffs`（`field/expected/actual/delta`），计入总数。
演示数据上跑：这三项全部为零，只剩那条人为的欠货漂移——说明造数与实现自洽。

测试 6 项：一致为空 + 四个字段各自漂移可检出 + 命令输出包含该层。

### 覆盖边界：哪些字段有不变式，哪些没有（2026-12-13）

`reconcile_inventory` 每次都会打印一行"未覆盖字段"。**零差异只代表已覆盖的字段一致**，
不代表所有计数都对。把盲区打在输出里，因为输出每天被看，文档不一定是。

| 状态 | 字段 | 依据 |
|---|---|---|
| 已覆盖 | `can_order_stock`、`hold_stock`、`inspect_stock`、`damage_stock` | 账本按 (质量, 锁定) 桶 |
| 已覆盖 | `onhand_stock` | 四桶之和 |
| 已覆盖 | `sorted_stock`、`picked_stock` | 两个暂存位余额 |
| 已覆盖 | `dn_stock` | 预订单明细之和 |
| 已覆盖 | `back_order_stock` | 欠货明细之和 |
| **未覆盖** | `ordered_stock`、`pick_stock` | 见下 |

#### 这两个为什么不急着做

它们的推导取决于一个尚未确认的业务口径：**部分拣货时，`pick_stock` 是只剩余量，还是保留原计划量？**

- 现有代码里两种痕迹都有（短拣分支曾用整行计划量扣减）；
- 选"只剩余量"与账本把已拣货移入 `__PICKED__` 的做法一致；
- 选"保留计划量"则更贴近"计划数不变、差异单列"的思路。

这是业务决策，不由我定。定下来之后补第六层，只需一个函数加几条测试。

### 对账第六层：承诺类计数（2026-12-13）

| 字段 | 推导 | 口径 |
|---|---|---|
| `ordered_stock` | 明细仍为 status=2 的预占量 | 已下达、尚未生成拣货任务 |
| `pick_stock` | 未完成任务 `pick_qty - picked_qty` | **只剩余量** |

`pick_stock` 采用"只剩余量"的理由：账本已把拣出的货移入 `__PICKED__`，
若 `pick_stock` 还保留原计划量，同一批货会在 `pick` 与 `picked` 两个口径里各算一次。

**这是默认选择，不是定论。** 若业务要求"计划量不变、差异单列"，改一个函数 + 同步三条测试即可，
其余五层不受影响。

覆盖边界随之清空：`UNCOVERED_FIELDS` 现在是空元组，命令不再打印提示行。
若日后新增计数字段却没做不变式，应把它填回去——**让命令如实说明盲区**，而不是让它看起来全覆盖。

测试 6 项：无承诺时为空、ordered 来自 status=2 预占、明细进入拣货后 ordered 归零、
pick 只算剩余、保留全量会被检出、已完成任务不计。

### 检测能力自检（2026-12-13）

"六层全绿"只说明**当前数据一致**，不能说明**每层真的会报警**。
一层若不报、或报在别的层，结果同样可能是绿的。

`inventory/tests/test_detector_coverage.py` 对六层各打一枪：
先造自洽的演示数据，再逐层注入一处漂移，要求**对应那层命中**；最后一例同时注入六处，要求六层全部触发。

这条测试保护的是"报警能力"，不是"数据正确性"。两者的区别：
数据错了但报警失灵，与数据没错，在绿灯里长得一模一样。

### 迁移日演练：期初结转后六层必须同时为零（2026-12-13）

`inventory/tests/test_migration_drill.py`：造一份**旧格式**数据（`stocklist` 计数 + `stockbin` 明细，
账本为空），跑 `seed_opening_balance()`，然后要求六层对账全部为零。

这是上线第一天的动作。不能为零说明期初口径有缺口，那就是当天会踩的坑。

#### 演练抓到的缺口：`picked_stock` 没有落点

原 `STAGE_FIELDS` 只结转 `asn_stock / pre_load_stock / pre_sort_stock / sorted_stock`，
**漏了 `picked_stock`**（已拣未发）。这批货已经离开货架、还没出库，物理上就在暂存区。

后果：迁移后这批货在账本里"消失"，第五层派生对账立刻报 `picked_stock` 差异，
而且会一直被当成"历史脏数据"——其实是期初漏了一步。

修法：`picked_stock -> __PICKED__` 纳入期初结转。

#### 顺带纠正一处旧认识

原测试把 `picked_stock` 与 `ordered/pick/back_order` 归为一类，称"承诺不能结转"。
这个归类不对：

| 字段 | 是货还是承诺 | 是否结转 |
|---|---|---|
| `picked_stock` | **货**（在暂存区） | 结转 |
| `ordered_stock` / `pick_stock` / `back_order_stock` | 承诺 | 不结转 |

现在拆成两条测试分别守住。

测试 4 项：六层归零、已拣进入 `__PICKED__`、重复结转幂等、命令输出零差异。

### 静态检查进入测试闸（2026-12-13）

`scripts/run-tests.sh` 新增 `1/3b static check`：对**本次改造涉及的模块**跑 pyflakes。

- 有发现即 FAIL；未安装 pyflakes 时跳过并提示（不因工具缺失而整体失败）；
- 只查改动过的模块（`domain/`、`inventory/services/`、`dn/services/`、`asn/services/`、`stock/services/`、`core/api.py`），
  避免历史代码的噪声把人劝退。

首次运行清掉 6 处真实残留：未使用的 `dataclass` / `StockBalance` / `Q` / `Sum` 导入、
一处死变量、以及一处被我删空的 `if/else` 分支（删代码时把分支体一起带走了，pyflakes 抓到了）。

最后一条值得记：**删掉一个变量时，容易连带删掉分支体**，而测试未必立刻变红（如果该分支只在特定参数下走到）。

### 对账性能：预占层的 N+1（2026-12-13，实测后修）

每日对账必须在大库上跑得动，否则影子期不具备可行性。实测（300 个 SKU）：

| 层 | 修复前 | 修复后 |
|---|---|---|
| 单头计数 | 17.7 ms / 6 次查询 | 不变 |
| 派生计数 | 17.9 ms / 7 次查询 | 不变 |
| **预占** | **1235.8 ms / 602 次查询** | **10.5 ms / 4 次查询** |

原因：`reconcile_allocation` 对每个 SKU 调一次 `_physical_available()`（内含两次查询）。
SKU 上千后，每天的对账会多出几十秒与上万次查询。

改法：一次取暂存位集合、一次按 SKU 汇总合格可用余额，纯 Python 比较。**查询数与 SKU 数量无关**。

防回退：`test_query_count_does_not_grow_with_skus` 用 `assertNumQueries(4)` 钉住，
并做过变异检验（改回逐 SKU 调用 → 该测试失败；恢复 → 通过）。

**为什么必须用查询数而不是耗时断言**：耗时会随机器波动，查询数是确定的；
N+1 这类退化在功能上完全正确、测试全绿，只有查询数能反映出来。

### 上架推荐的规模表现（2026-12-13，实测）

大库位量下的实测（临时脚本，非测试）：

| 场景 | 耗时 | 查询数 | 命中 |
|---|---|---|---|
| 2000 库位，全空 | 53.7 ms | 2 | 合并（有同 SKU） |
| 2000 库位，指定区域 | 48.5 ms | 2 | 同上 |

结论：**没有 N+1**，查询数固定为 2（一次取库位、一次按库位汇总余额），
耗时随库位数线性增长但在可接受范围（2000 个约 50ms）。

代价是**一次性把所有库位读进内存**（构建候选列表）。库位量到几万时需要改为
按区域/距离分页取候选——这件事记在这里，等真实数据确认库位规模后再决定，不提前优化。

回归测试：`inventory/tests/test_putaway_scale.py`，用 `assertNumQueries(2)` 钉住查询数，
并验证指定区域不会额外增加查询、同输入同结果。

### 收口清单补漏：单条移库（2026-12-13）

上一轮只替换了 `StockBinViewSet.update`（批量移库），**漏了 `create`（单条移库）**——
它是同一套 3×3 分支的完整复制品，连"移完删除全库零行"都照抄了一遍。

这次一并收口：174 行 → 36 行，改走 `move_bin_stock()`。
`stock/views.py` 现在 `grep -c "stocklist.objects"` 为 **0**。

为什么这类漏项危险：同一个动作有两份实现时，改一份、漏一份，两边行为会慢慢分叉，
**而且测试通常只覆盖其中一份**（当时只测了批量）。这次的测试补了单条的 5 项，
包含幂等与"同属性移库不改桶"。

教训：收口一个动作时，应该按**路由**去找，而不是按函数名——
`create` 这个名字看起来像"新建库存"，实际做的是移库。

### 路由级守卫：写端点不得直接改库存（2026-12-13）

上一轮漏掉 `StockBinViewSet.create` 的教训说明：**靠人维护"已收口清单"会过期**，
而按函数名找会漏掉名字与语义不符的入口。

改为机器扫描（`core/tests/test_no_direct_stock_writes.py`）：

1. 从 `asn/dn/stock` 的 `urls.py` 解析出全部非只读端点（post/put/patch/delete）；
2. 逐个取视图方法（含 `_confirm` 一类内部实现）的源码；
3. 断言其中不含直接写库存表的写法（`stocklist.objects.update/create/save`、
   `stock.*_stock =` 赋值、`stock.save()`）。

**并且做了变异检验**：往某个端点里塞一行 `stocklist.objects.filter(...).update(...)`，
守卫必须变红；移除后恢复绿灯。否则这条测试可能只是"扫到空集合、永远绿"。

顺带修掉两处手写赋值（ASN 预装 / 预分拣），改走 `adjust_counters`。
过程中发现白名单缺失 `pre_load_stock` / `pre_sort_stock` —— 这正是统一入口的价值：
**它把"哪些字段允许改"变成一个显式清单**，写错立刻报错，而不是悄悄改掉一个不该动的字段。

### 守卫覆盖面（2026-12-13 实测）

`test_no_direct_stock_writes` 已从"3 个 app"扩到**全部 28 个已挂载 app / 108 个写端点**：

- 扫描范围由 `greaterwms/urls.py` 决定，不再靠人工名单；
- 单独断言"扫过的 app 数 == 已挂载 app 数"，新增 app 若没被扫到会立刻红；
- 断言"写端点数 > 20"，防止解析逻辑坏掉后退化成扫空集合；
- 变异检验：往端点里塞一行直接写库 → 测试失败；移除 → 通过。

**一个观察（未改动）**：`cyclecount`（盘点）有 3 个写端点，但都不回写库存——
`GetGoodsCyclecountViewSet` 直接继承 `StockBinViewSet`。也就是说盘点结果目前只落在盘点单上，
不影响库存。这是既有行为，属产品范围，不在本次账本改造职责内，记录待产品确认。

### 状态码一致性守卫（2026-12-13）

领域层把"旧系统整数码"写在枚举里（`AsnState.SORTED.legacy_code == 4`），
而视图/服务里仍有 `dn_status == 4` 这类字面量比较。两边一旦分叉**不会报错**，
只表现为"某条分支永远不命中"——业务上就是某类单据卡住不动。

`core/tests/test_document_state_codes.py` 做四件事：

1. 同一枚举内整数码不重复（重复则两种状态无法区分）；
2. 模型字段默认值必须是已声明的码；
3. 迁移表的目标状态必须是已声明状态；
4. 扫描代码里所有 `dn_status/asn_status` 比较（覆盖 `==` / `!=` / `=` / `in (…)`），
   字面量必须在枚举里存在。

两条防"空转"的设计：先断言匹配到至少 10 处再判违规；并做变异检验
（塞一个 `dn_status == 7` → 测试失败；移除 → 通过）。

现状：全仓库只剩 6~10 处字面量比较，其余均已改用枚举/迁移表——说明收口是有效的。

### 服务自带事务（2026-12-13，消除隐式契约）

**问题**：`move_bin_stock` / `putaway_lines` / `dispatch_document` 自身不开事务，
全靠视图里那句 `with transaction.atomic():`。任何一个入口忘记包（或将来从命令、脚本调用），
中途异常就会留下半截数据：账本已扣、旧表未减、单据状态没改。

这类缺陷不报错、不告警，只在故障时把账弄歪，事后很难定位。

**改法**：原函数改名 `_xxx`，对外函数只做一件事——开事务再调用，参数 **kwargs 透传。
视图里原有 atomic 变成嵌套（savepoint），无害。服务从此可被单独调用。

**验证**：`core/tests/test_failure_injection.py` 四组用例（移库 / 上架中途 / 发运 / 业务异常），
**测试本身不包 atomic**——否则测的是测试的包装而不是服务。
变异检验：把 wrapper 的 `with transaction.atomic()` 改成 `if True:`，三组用例全部变红；恢复后通过。

> 这条特别值得记：我第一版测试自己包了 atomic，跑出来"全绿"但什么都没证明。
> 去掉外层包装、再做一次变异，才确认服务真的会回滚。

### 崩溃后的重试语义（2026-12-13）

比"重复点击"更真实的场景是：请求写到一半崩溃 -> 前端重试 -> 必须成功且**只生效一次**。

关键条件：**失败那次不能留下幂等记录**。若幂等键在回滚前已落库（或写在独立事务里），
重试会被判成"已处理"而跳过，结果是**货没动、系统认为动了**——比重复扣减更隐蔽。

`core/tests/test_crash_retry.py` 三组（移库 / 上架 / 发运），每组三步：
失败 -> 重试生效 -> 再重试不重复。断言包含"失败后流水必须为 0"。

**变异检验选错支点的教训**：先把 `transfer` 里的内层事务去掉，测试仍然全绿——
因为服务 wrapper 还包着 atomic，整个动作依旧原子。变异点必须选在**真正的支点**上；
改成去掉服务 wrapper 的事务后，三组立即变红。
这说明"变异检验通过"不等于"变异点选对了"，选错会给出虚假信心。

### 重放语义：账本幂等 ≠ 业务幂等（2026-12-13）

重试风暴测试（PG，8 线程同键并发）暴露出一个**只在并发/重试下才出现**的缺陷：

```
账本 100 -> 93（只转移一次，正确）
旧库位明细 100 -> 44（被扣了 8 次）
```

原因：幂等判断在 `transfer()` 内部（唯一键冲突 -> 返回既有流水），
而旧库位行的扣减在它之后**无条件执行**。重放的请求没动账本，却照样改了旧表。

**修法**：`transfer()` 在命中既有流水时给返回对象打 `replayed=True`（瞬态属性），
三个服务（移库 / 上架 / 发运）据此直接返回，不再触碰旧表。
另：`putaway_lines` 的幂等键原先含"已上架量"（可变），重试时键会变，导致重复执行；
现在优先使用请求级 `request_id`（视图传 `X-Request-ID`）。

**遗留限制（已显式测试）**：上架若不带 `request_id`，仍会重复执行。
`test_putaway_without_request_id_double_applies_known_limitation` 断言了这一行为，
将来改成稳定键时该测试会红，提醒同步更新文档。

**一处没有单方面改判的语义**：有人说"重复发运应幂等成功"，但既有测试明确要求报错
（`test_duplicate_dispatch_rejected`）。我保留报错契约，只把文案从
"该单没有待发运明细"改成"单据已发运，无需重复操作"——前者会让人以为单据丢了。

### 写放大实测：批量上架（2026-12-13）

单个动作的 SQL 数量会直接变成现场延迟，所以要量出来而不是感觉。

| 批量 | SQL 条数 | 其中写/事务 | 耗时（SQLite 本机） |
|---|---|---|---|
| 1 行 | 29 | 17 | 18.8 ms |
| 5 行 | 69 | 37 | 38.7 ms |
| 20 行 | 219 | 112 | 114.5 ms |
| 50 行 | 519 | 262 | 263.2 ms |

**结论：线性增长（每行约 10 条 SQL），量级可接受，不做批量化改造。**

理由不是偷懒：50 行对应一次集装箱收货，操作员等 0.26 秒没问题；
而把逐行流程合并成集合写，会动到锁顺序与幂等键构造——那正是前几轮刚修好的地方
（AB-BA 死锁、幂等重放、跨行扣减）。为 0.2 秒去动这三处，风险远大于收益。

**但不是放任**：`asn/tests_batch_cost.py` 把基线钉住——
20 行不得超过 300 条 SQL（实测 219，留 35% 余量），并断言 15 行与 5 行的查询数
处于线性关系（约 3 倍，若接近 16 倍说明出现了嵌套循环）。

**未测的部分（如实记录）**：发运（dispatch）的批量明细未单独测量。
结构与上架同为"逐明细"循环，若现场出现大批量发运慢的情况，用同一测法补测即可。

### 决策源：可用量看账本（2026-12-13 验证）

切换的本质是"以账本为准"。但"以账本为准"若只体现在写入流程，而某个判断仍读旧字段，
就会出现——账本还有货、系统却说不足；或账本已空、系统仍允许下单。

这类问题在影子期**完全看不出来**（两边数值一样），只在出现差异那一刻暴露。

`core/tests/test_decision_source.py` 故意制造差异来验证（旧字段与账本不一致时跟谁走）：

| 场景 | 期望 | 结果 |
|---|---|---|
| 旧字段 `can_order=0`，账本 100 | 可用量 = 100，预占成功 | ✅ |
| 旧字段 `can_order=100`，账本 0 | 可用量 = 0，预占被拒 | ✅ |
| 上架推荐 | 按账本余额给库位建议 | ✅ |

结论：**预占/分配、上架建议都以账本为唯一依据。**

### 仍依赖旧字段的一处（有意保留）

`dn/services/release.py::_move_legacy_counters` 在下达时校验 `can_order_stock >= qty`。

这不是"可用量判断"，而是**旧计数器自身移动的前置条件**：它要执行
`can_order -= qty`，若旧字段本身已不对却硬扣，会把它扣成负数，把问题藏起来。
所以这里选择"报错让人先核对"，与"账本为权威"并不冲突——账本决定能不能卖，
旧字段只决定"这次投影能不能安全执行"。

切换后的处理：把这一处换成账本判断并停止维护旧字段。这属于切换动作的一部分，
不在影子期做——影子期的目的正是让两边先一致，使这一步没有语义变化。

### UI 显示仍是旧字段

库存列表页返回的仍是 `stocklist` 的计数字段。切换后需改为按账本聚合输出，
否则页面显示与系统决策会不一致（典型现象：页面显示有货、下单却被拒）。

### 流水余额回填的可信度（2026-12-13 并发实测）

`stock_move` 的 `from_balance_after` / `to_balance_after` 是事后复盘时"那一刻剩多少"的唯一依据。
它和数量是**分开写的**，所以一旦错乱，账面总数仍然是对的——**不会触发任何对账告警**，
只在查历史时把人带沟里。

实测（PG，6 线程同库位并发各移 1 件，初始 100/0）：

| 断言 | 结果 |
|---|---|
| 每条流水自洽：源结余 + 目标结余 = 总量 100 | ✅ |
| 源结余恰好覆盖 94..99、目标恰好覆盖 1..6（不重复、不缺失） | ✅ |
| 最小源结余 = 最终源余额、最大目标结余 = 最终目标余额 | ✅ |

结论：回填可信。写入顺序是"先转移、再读结余回填"，两步都在同一事务内，
且两行按 id 有序加锁，因此读到的结余就是这条流水造成的结果。

**一处我自己写错的断言**：第一版写成"源结余 − qty == 目标结余"，
那只有"同一库位进出"才成立；移库不改变总量，正确不变量是**相加等于总量**。
断言写错时测试会红，但那红说明的是测试有问题，不是代码——这种时候不能急着改代码。

并发用例已加入 `run_concurrency_pg.sh` 默认集，验收会覆盖。

### 审计与流水的追责链（2026-12-13）

两类记录互补：`core_state_transition`（谁在什么状态做了什么）与 `stock_move`（货怎么动）。
**断层会让追责失去意义**：出问题时无法回答"是这个操作让货少了吗"。

`manage.py trace_audit --tenant <t>` 查三项，刻意**不做"数量必须相等"的断言**：

| 检查 | 不通过意味着 |
|---|---|
| 流水引用的单据不存在 | 孤立库存变动，追不到单据 |
| "应当动库存"的迁移却无流水 | 货动了没记录，或状态推进了没操作 |
| 审计 seq 不连续 | 漏记或删除（审计已不可信） |

**为什么不能一刀切**：状态迁移与库存影响不是一一对应——

- 下达（1→2）只预占，不动物理库存；
- 取消在未拣货时只改状态；
- 一张单可能多次部分上架（多笔流水对一次迁移）。

所以只查"方向性缺失"：本该有流动的地方一条都没有。这才是追责链真正会断的位置。

已并入流程演练（5b 步），每日可在体检之后跑一次。

### 预占的终态：发运必须把预占推进到 shipped（2026-12-13）

先验证了一个怀疑：**单据终结后预占会不会泄漏、把可用量永久占掉**。

实测（下达 10 件 → 拣货 → 发运，逐步打印状态）：

| 阶段 | 预占状态 | 可用量 | 阻塞态残留 |
|---|---|---|---|
| 下达后 | allocated | 90 | — |
| 拣货后 | picked | 90 | 0 |
| 发运后 | **picked** | 90 | 0 |

结论：**没有泄漏**。`picked` 不在阻塞集合（`BLOCKING_ALLOCATION_STATES` 只含
open/allocated），所以可用量不会被重复扣；取消路径也会把 open/allocated/picked 一律释放。

但暴露了另一件事：**`AllocationState.SHIPPED` 从定义那天起就没被写入过**。
于是发运后预占永远停在 `picked`，数据上「已发运（货已出库）」与
「已拣待发（货还在已拣暂存）」长得一模一样，排查只能靠单据状态反推。

已在 `dispatch` 收尾处补上 `picked -> shipped`（只推进这一种，短拣置为 released 的行保持终态）。
`inventory/tests/test_allocation_terminal.py` 固定四条不变量：

1. 发运后必须是 shipped；
2. 任何终点之后不存在 open/allocated/picked 残留；
3. shipped 是**终态**——释放逻辑不会命中它（否则一次清理能让已出库的货"复活"成可用量）；
4. 推进到 shipped 不改变可用量，且不得把它加进阻塞集合。

变异检验：去掉推进后 2 项测试变红。

### 孤儿预占：账本正常、可用量却永久消失（2026-12-13）

上面证明"正常流程不泄漏"，但还有一条路：**单据被绕过流程删掉**
（ORM 直删、导入脚本、人工 SQL），预占会永远停在 allocated。

它为什么难发现：预占占掉可用量，**账本完全正常**，
六层对账的「预占 ≤ 可用量」不变量也不会报警。现场只表现为"明明有货却怎么都下不了单"。

`inventory_check` 增加一项检查：仍处于阻塞态、但对应单据**不在**
1→2/3/4（等待拣货）状态的预占，逐行报出并给样例（`dn:DN-DEMO#3x8` 这种格式，便于直接定位）。

- 这条检查加上后，**当场在演示库里抓到一行真的**：种子脚本只调服务、没推进单头，
  于是出现"单头=预订单 / 明细=拣货中 / 预占仍占用"的三方不一致。
  已修种子（服务层只推明细，单头归视图层，直连服务时必须自己补）。
- 测试 5 项，**两个方向都测**：该报的三类（已终结、已软删、单据不存在）要报在具体文案上；
  不该报的两类（正常待拣、已释放/已发运）必须通过。
- 变异检验：摘掉"计入需处理项"后 3 项变红。

一条方法论上的记录：这组测试第一版是**以错误理由通过的**——
只断言"体检失败"，而别的层（单头计数）也会让体检失败，摘掉孤儿判定后依然全绿。
**断言必须落在被验证的那条判定上**，否则测试只是在证明"体检会失败"。

### 预占表的增长：不归档，但把热路径隔离出来（2026-12-13 实测）

预占行只增不减（发运/取消只是改状态）。按每天 500 单 × 5 行算，一年约 90 万行。
先测清楚“长了会怎样”，再决定要不要归档——不凭感觉加清理任务。

PG 14，单租户单 SKU，历史终态行（shipped/released/picked）逐步增加，
同时在途单据固定 200 行（`allocated`）：

| 历史终态行 | `allocated_qty` 中位/P95 | `available_for` 中位/P95 | `reconcile_allocation` |
|---|---|---|---|
| 0 | 1.0 / 1.1 ms | 2.7 / 3.0 ms | 4.5 ms |
| 1 万 | 3.6 / 3.8 ms | 5.3 / 5.7 ms | 4.6 ms |
| 10 万 | 27.4 / 29.1 ms | 29.8 / 33.5 ms | 5.1 ms |

**比预想的糟**：原索引 `(tenant_id, sku_id, state)` 的第三列根本没被用上。
执行计划显示 `Index Cond` 只有 tenant+sku，`state` 落在 `Filter` 里：

```
Index Scan using stock_alloc_tenant__e1da02_idx
  Index Cond: (tenant_id = ... AND sku_id = ...)
  Filter: (state = ANY ('{open,allocated}'))
  Rows Removed by Filter: 100000        <-- 历史行全被扫过一遍
```

于是查询成本随历史线性增长。而 `available_for()` 是**每次下达的每一行**都会调用，属于热路径。

**改法：部分索引，只索引仍占用可用量的行。**

```python
models.Index(fields=["tenant_id", "sku_id"], name="idx_alloc_active",
             condition=models.Q(state__in=["open", "allocated"]))
```

改后同样测试：

| 历史终态行 | `allocated_qty` 中位/P95 | 说明 |
|---|---|---|
| 1 万 | 1.1 / 1.3 ms | 与历史无关 |
| 10 万 | 1.0 / 1.2 ms | 同上 |
| 30 万 | 1.1 / 1.2 ms | 同上（改前 10 万就要 27ms） |

执行计划变为 `Index Scan using idx_alloc_active`，扫描 200 行，`shared hit=10`。

**决定：不做归档/删除。**
理由：热路径已经与历史行数解耦，剩下的成本只是磁盘与备份体积（30 万行约几十 MB 量级），
而归档要引入“把预占搬走”的新流程——那是刚修过的幂等/重放的地盘，风险大于收益。
`inventory_check` 增加一行可见性：`预占行：活跃 X 行 / 终态 Y 行`，让它长到需要处理时**看得见**，
而不是某天备份变大才回头找原因。

**如实记录的局限**：
- 只测了单租户单 SKU 的分布。多租户下每个租户的行数更少，热路径只会更快；但 `reconcile_allocation`
  是**按租户全量聚合**，30 万行时 4~5ms，若单租户到百万行需重测（可能要考虑按状态分区）；
- 部分索引只覆盖 `open/allocated`。如果有人把“阻塞态”定义改了而没同步索引条件，
  查询会静默退回全表过滤——`inventory/tests/test_allocation_index.py` 钉住了这两者一致。

### 期初之后的第一批业务，以及被漏掉的 `goods_qty`（2026-12-13）

迁移演练原本只验到"期初结转后六层为零"。但上线第一天不会停在那里——
结转完立刻就有收货上架、移库、发货、盘点。`inventory/tests/test_opening_then_business.py`
接着往下跑四步，每步之后都要求六层仍为零：

| 步骤 | 做什么 | 结果 |
|---|---|---|
| 上架 | 期初留在分拣暂存的 5 件上到真实库位 | 零差异，总量不变 |
| 移库 | 货架间移动 4 件 | 零差异，总量不变 |
| 发运 | 下达 → 分拣任务 → 拣货 → 发运 2 件 | 零差异，总量 −2 |
| 盘点 | 录入实盘（按 D6 不调账） | 账本不动，零差异 |

**这一步抓到了一个漏检字段：`goods_qty`。**

期初结转后直接发运，报的是：

```
PreconditionFailed: 发运数量超出账面: G1 goods_qty=-2, picked=3
```

原因：`goods_qty` 是"累计入库 − 累计出库"的总持有量，发运用它做前置校验，
但**它不在任何一层对账里**。期初只把存量放进账本，没有校对旧的总量字段；
一旦两者不一致，账本仍然平、对账不报，直到某天发货突然被拒——
现场看到的是"明明有货却说没货"。

已补进第五层（派生计数），与 onhand/sorted/picked/dn_stock 一起校验。

**口径要小心**：`goods_qty` 只算**过了分拣的货**。旧系统在分拣时给它增量
（`sorting.py`：`goods_qty += delta`），所以 `asn_stock`（在途）、
`pre_load_stock`（待卸）、`pre_sort_stock`（已到场未分拣）**不计入**。
于是校验式是：

```
goods_qty == 在库桶之和 + 已分拣暂存 + 已拣暂存
```

而不是"账本全量（含所有暂存位）"。第一版按全量写，会对有在途库存的租户**天天误报**——
那种检查最终会被关掉。现在有一条专门的用例守着这个口径
（`test_in_transit_staging_not_counted_in_goods_qty`）。

**副作用（有价值的）**：新检查一上线，7 个旧夹具立刻变红，因为它们都只造了账本、
没给 `goods_qty`。那说明这些夹具本来就"不自洽"——现实里 `goods_qty` 不会凭空是 0。
逐处补齐后全部转绿。

### 入库路径原本不入账（2026-12-13 实测，已补）

起步要验证的是"货在待卸/待分拣时会不会被当成可用库存卖掉"。答案是**不会**（暂存位都不计入可用），
但顺着查下去发现更大的问题：**切换后的真实收货，账本一行都不写**。

旧入库流程只动计数桶：

```
建单     goods_qty +q, asn_stock +q
到货     asn -q, pre_load +q
开始分拣 pre_load -q, pre_sort +q
分拣结算 pre_sort -期望, sorted +实收, goods_qty += 溢余-短缺
上架     sorted -q, onhand +q        <-- 只有这一步原本写账本
```

实测（新租户，收货 10 件）：

```
建单/到货/开始分拣/分拣结算后：账本始终为空
层5 报差异：sorted_stock 期望 0 实际 10
尝试上架 -> PreconditionFailed: 库存不足 __STAGE_SORTED__ 当前 0，需要 10
```

后果：影子期第一天就会红，且第一批真实收货**根本没法上架**——这是上线当天就会撞上的问题，
不是理论风险。

**补法**：`asn/services/inbound_ledger.py` 提供五个入口，在旧计数旁双写账本：

| 旧动作 | 账本转移 | 幂等键 |
|---|---|---|
| 建单 | 外部 → `__STAGE_ASN__` | `asn:order:租户:单号:行` |
| 取消/删除 | `__STAGE_ASN__` → 外部 | `asn:cancel:…` |
| 到货 | `__STAGE_ASN__` → `__STAGE_PRE_LOAD__` | `asn:arrive:…` |
| 开始分拣 | `__STAGE_PRE_LOAD__` → `__STAGE_PRE_SORT__` | `asn:sort_start:…` |
| 分拣结算 | `__STAGE_PRE_SORT__` → `__STAGE_SORTED__`（实收）<br>短缺 → 外部，溢余 ← 外部 | `asn:sort / sort_short / sort_over:…` |

状态一律 `GOOD/FREE`，与期初结转写暂存位的口径一致；否则上架时从 `GOOD/FREE` 扣不到货。

`asn/tests_inbound_ledger.py` 6 项固定：每步账本都对、六层始终为零、**上架前不可卖**、
短收退回、溢余入库、重放不翻倍（外加"没开始分拣就结算"必须报错）。
`asn/tests_inbound_wiring.py` 5 项守**接线**——账本写入是"在旧流程旁加一行"，
最容易被后续重构悄悄删掉，而删了业务照样能跑，只是账本又空一路。

### 更正：`goods_qty` 的口径（上一版写错了）

上一节曾按"goods_qty 只算过了分拣的货"实现校验，理由是旧系统在分拣时给它增量。
核对全部写入点后确认这是**错的**：

- ASN **建单**就 `goods_qty += qty`（同时在途桶 +qty），取消时对称减回；
- 分拣只按"收多/收少"增量（`overage - shortage`），正常收货不变。

所以 `goods_qty` 从建单起就包含在途货，正确口径是**账本全量（含所有暂存位）**。
上一版按"过了分拣"写，会让有在途库存的租户**天天误报**。
已改回，并留了一条用例（`test_in_transit_is_counted_in_goods_qty`）守这个口径——
它同时断言"在途已入账但总量没跟上时必须报出来"。

教训：**判断字段口径不能只看一处增量，要把所有写入点列出来**。当时只看了 `sorting.py` 一行。

### 顺带修掉一个门禁漏洞

`scripts/run-tests.sh` 原本写的是 `test core inventory integration asn.tests_sorting_zero_row`，
也就是 `asn` / `binset` / `cyclecount` 三个 app **只有单个文件在门禁里**，
其余测试（含入库账本、库位删除防线、盘点不碰账本）**从来没被跑过**。
现在改为 `test core inventory integration asn binset cyclecount`，门禁从 467 项涨到 489 项。

这类漏洞很隐蔽：测试文件都在、也都"绿"，只是没人执行它们。

### 出库取消：两个只在"事后对账"才看得见的缺陷（2026-12-13 实测）

入库侧发现"整段不入账"后，用同样方法把出库每个动作对齐了一遍。
出库的账本写入是齐的（拣货 `库位→已拣`、发运 `已拣→外部`、取消 `已拣→原库位`），
但**取消**这个逆向动作有两个缺陷，都不会报错：

**① 预订单取消后 `dn_stock` 不回吐。** 建单时视图给 `dn_stock += qty`，
取消的分支只处理了"已下达 / 拣货中 / 已拣"，没有"仅预订单"这一种。
后果：层5 每天报一条 `dn_stock 期望 0 实际 N`；而 `dn_stock` 又是下达时
"预订单占用是否足够"的前置校验依据，虚高会放过本应拒绝的场景。

**② 重复取消会二次退回承诺。** 取消时若该行没有任务、且预占存在，就把
`ordered` 退回 `can_order`。第二次取消（响应丢失后重试）时任务已被置为作废、
预占已是 `released`，但这个分支仍然命中，于是**再退一次**：

```
第一次取消后可用 12 -> 第二次取消后可用 16（凭空多 4）
```

账本一动不动，六层对账能看出来，但现场只会看到"可用量怎么变多了"。

已修：① 增加预订单分支（`dn_stock -= 需求量`，超出则截到 0 并把偏差计入返回值，
不阻断取消——计数漂移不该让人取消不了单据）；② 退回承诺前要求预占**仍活跃**
（`open/allocated`），已释放的不再重复退。

`core/tests/test_dn_cancel_states.py` 5 项：四个状态各取消一次（六层为零、
可用量恢复到 12、预占 released）、预订单回吐、重复取消不双退。
变异检验：分别去掉两处修复，各红 1 项。

### 三个容易出事的动作为什么是对的（2026-12-13 实测，附回归护栏）

这几条查下来**没有缺陷**，但都补了测试——因为"现在对"不等于"以后还对"。

**① 部分拣货后取消**（拣 6 件、剩 4 件拣不到，然后取消）：

```
下达+分派：可用 0，预占 allocated 10
只拣 6：  可用 4，预占 picked 6（短拣 4 已回可用）
取消后：  可用 10，预占 released 6，六层全零
```

已拣的 6 件沿 `__PICKED__ → A-01` 反向转移回货架，短拣的 4 件早在拣货时就回了可用，
两者不重叠、不重复退回。`core/tests/test_dn_cancel_states.py` 之外由本轮探针验证。

**② 库位属性变化**（正常→冻结/待检/破损）：账本状态与四个旧计数桶同步联动。

| 移到 | 账本状态 | 旧计数 |
|---|---|---|
| 冻结位 H-01 | `GOOD/HOLD` | `can_order −2`、`hold +2` |
| 待检位 I-01 | `QC/HOLD` | `inspect +2` |
| 破损位 D-01 | `REJECT/HOLD` | `damage +2` |

`onhand` 不变（总量没动），可用量随之下降，六层全程为零。

**③ 冻结货不可卖**：可用 4 + 冻结 2 时下达 6 件，实际只预占 4、任务只分派 A-01 的 4 件、
缺口 2 由 `backorder_qty` 返回。冻结货没有被当成可用库存卖掉——这是最要紧的一条，
因为冻结通常意味着"质量待判"或"已被别的客户订走"。

三者都有回归护栏：`inventory/tests/test_state_and_frozen.py`（5 项）。

### 短发之后：缺口必须留得下痕迹

按 H2 决定"缺货不建单、只返回数字"。实测发现一个副作用：

```
需求 6、只拣 4、发运后
单头状态=5（已发运）  明细 goods_qty=6 picked_qty=4 状态=5
back_order_label=False  层4 欠货差异=0
```

**缺口 2 件只存在于那对数字里**，没有任何报表指向它。客户两周后来问"少的那批呢"，
现场得靠翻明细才知道——而单据看起来是"已发运完成"。

处理方式：**不改计数、不建单**（尊重 H2），只在 `inventory_check` 里列出来：

```
[提示] 已发运但短发：1 行（样例：DN-1/G1 需求6实发4）——按 H2 不建欠货单，这里只做可见性
```

是"提示"而不是"需处理"：短发是合法业务，不该让体检退出码失败。
`core/tests/test_dn_short_ship.py` 2 项（短发可见、足量发运无提示）。

### 盘亏了怎么修：显式调账（决策 D14）

盘点按 D6 不自动调账。但"真的盘亏了"必须有出路，否则现场会手改库或把货"移库到虚拟位"，
两者都没有流水、没有原因——那是屎山的起点。

`inventory/services/adjustment.py` 提供 `adjust_to_actual()`，
配 `manage.py adjust_inventory` 命令：

```
manage.py adjust_inventory --tenant demo --bin A-01 --goods G1 \
    --actual 8 --reason "盘亏（破损未登记）" --operator 张三
```

一次调账动三处（同事务）：账本转移（`ref_type=adjust`，盘亏出外部 / 盘盈从外部入），
旧计数（`goods_qty`、`onhand_stock`、按库位属性对应的桶），旧库位明细。
调完六层仍为零——`inventory/tests/test_adjustment.py` 10 项守着，
包括"盘亏吃掉预占必须拒绝"和"同目标重复执行不重复记账"。

**实现时踩到的一个哨兵坑**：账本里"无批次"存的是 `NO_BATCH = 0`，**不是 NULL**。
第一版按 `batch_id=None` 查，永远查不到行，于是 `before=0`，
把"盘亏 2 件"算成了"盘盈 8 件"。这类错误不会报错，只会让账面静默错位。
现在服务里显式把 `None` 规整成 `NO_BATCH`。

**顺带统一了一处重复**：`库位属性 → (质量, 锁定) → 旧计数桶` 的映射原来在
`putaway`、`bin_move`、`projection` 三处各写一份，任何一处漂移都会表现为
"某天对账突然多一条差异"。已收进 `domain/buckets.py`，三处引用同一份。

### 明细行也有状态门槛（决策 D15）

单头有状态机把着，但明细行走的是另一套视图（`detail/` 的 post/put/delete）。
查下来是一处不对称：

| 端点 | 旧行为 |
|---|---|
| 明细 `update` | 要求单头=1 |
| 明细 `destroy` | 只放行欠货行 |
| 明细 `create` | **只校验单头存在，不看状态** |

实测：DN 已发运(5)、拣货中(3)、ASN 已收货(4) 时，POST 仍能新增一行明细。

后果：已发运的单据凭空多出一条永远发不出去的需求；入库单已收货后又多一条永远不会到的到货行。
对账甚至可能是平的（`dn_stock` 与预订单明细同步增加了），**但业务事实已经错了**，
而且没人会去翻一张"已发运"的单看有没有多出来的行。

已修：`create` 要求单头为草稿态，否则 4xx 并说明"请先取消或新建单据"。
`core/tests/test_detail_guard.py` 5 项守着（发货/拣货中/已收货均拒绝，草稿允许）。
变异：分别去掉两个守卫，红 2 项 / 红 1 项。

### 最隐蔽的一类错误：借用别的单据的货（决策 D16）

用矩阵法把服务函数放到"不该在的状态"里跑，抓到一个对账看不出来的缺陷：

```
A 单已拣 4 件（__PICKED__=4，未发运）
B 单已拣 4 件并完成发运
取消 B -> 成功
结果：A-01=16、__PICKED__=0     （A 的 4 件被挪回货架）
层1 差异 = 0
```

取消只按任务 `picked_qty` 从 `__PICKED__` 退货，而**发运不会把任务标记成已发运**。
已出库的单据被当成"还没发"，退的是别的单据暂存的货。

账本总量不变、六层全零，货位却错了。之后 A 单发货会发现暂存位是空的，
而现场无法从数据看出发生过什么。

已修：取消前检查是否已有明细进入"已发运"，有则拒绝。

**一个实现教训**：第一版按**单头状态**拦，结果把正常取消路径也拦掉了——
因为视图是 `apply_transition(->9)` 之后才调服务。判据必须落在**明细状态**上。
这也说明"服务层守卫"必须考虑调用方的顺序，否则守的是调用方的时机而不是业务事实。

矩阵里另外几处的结论（都正确）：

| 场景 | 结果 |
|---|---|
| 重复下达（dn_stock 有余量） | 拒绝："该单据行已预占" |
| 重复生成拣货任务 | 拒绝："该单已生成拣货任务" |
| 重复发运 | 拒绝："已发运，无需重复操作" |
| 重复上架同明细 | 拒绝："待上架明细不存在或已完成" |
| 草稿单直接发运 | 拒绝，且报错写明"没有已拣明细（单头状态 1）" |

### 拣货任务的状态是"拣货事实"，不承担"发运语义"（2026-12-13 核过）

上一节修掉"取消已发运单"时留了个尾巴：发运之后任务仍停在 `picking_status=1`（已拣），
看起来像"还有货没发"。实测结论是**良性残留**，但要把结论写死，否则以后会有人"顺手清理"。

三条事实：

| 事实 | 依据 |
|---|---|
| 没有逻辑按任务状态统计"待发运" | 层6 承诺只看 `picking_status=0`（未开始）；体检的"未开始任务"同样只看 0 |
| 重复确认拣货会被挡住 | `confirm_picking` 只挑 `picking_status=0` 的任务，第二次找不到 → "拣货任务不存在或已完成" |
| 因此发运后停在 1 不影响对账，也不影响发货安全 | 层1~层6 全零；账本总量正确 |

**反过来才是风险**：如果哪天把 `picking_status=1` 也纳入"待发运"或"可确认"，
就会出现**重复拣货、重复扣账**。`core/tests/test_task_residual.py` 3 项就是这个底线：
重复确认被拒且账本不动、发运后仍不能被确认、已发运任务不计入"未开始任务"。

变异检验：把 `confirm_picking` 的筛选从 `picking_status=0` 放宽成 `(0, 1)`，
重复确认的用例立刻转红——说明这道防线是真的在起作用，不是碰巧。

### 把"还有没有人在写旧表"变成一条命令（C3 半自动，2026-12-13）

切换前最怕的不是没做完，而是**混跑**：旧页面/旧脚本还在写 `stocklist`，
对账就会一直冒出差异，而且这些差异会盖住真问题。原清单里 C3"停止一切对旧表的写入"
只能人工排查——人工排查的实际结果通常是"应该没有了吧"。

`manage.py legacy_write_probe --tenant <t> [--minutes 60] [--fail-on-suspect]`：

判据很窄但很硬——**旧表动了，而账本流水、预占、单据、运维留痕全都没有**。

> 运维留痕（`ops_log`）是后来补进判据的："以账本为准修旧字段"是合法修复，
> 但它改的正是旧表。没有留痕时探针会把合法修复报成 HIGH——
> 越认真修数，越像出事故。现在窗口内有 `manual_fix` 等留痕即视为可归因。

| 情况 | 结论 | 建议 |
|---|---|---|
| 安静期旧表被改，其它全无动作 | `LEGACY_WRITE_HIGH` | 还有旧路径在写，先停再切 |
| 有其它活动，但某些商品的旧表变更找不到归因 | `LEGACY_WRITE_LOW` | 人工看一眼或换安静期再跑 |
| 旧表变更都能归因 | `LEGACY_WRITE_CLEAN` | 通过 |

**为什么分级**：过渡期新代码本来就在写旧表（双写投影），一刀切会天天误报；
天天误报的检查一定被关掉。只有"全都没动、旧表却动了"才配失败退出。

**边界（实测出来的，不是猜的）**：
- 旧页面若"连单据一起改"，单据时间戳会掩盖它，探针抓不到；
- 因此最佳用法是**业务安静期**（下班后/周末）跑；
- 它证明"现在没人写"，不证明"旧入口已删"——后者仍需人排查菜单/脚本/端口。

**演练里的发现**：把探针接进 `verify_flow.sh` 后，正向断言（"业务活动期应 CLEAN"）
直接红了——因为 `drill seed` 是**直接写库存行与余额、不落 `StockMove`** 的
（同一次演练里 `trace_audit` 也显示"流水 0 笔"）。这不是产品缺陷，是夹具抄了近路，
也顺带说明：**一个绕开流水造出来的数据集，本来就不该被当成"业务活动期"**。
所以演练只保留反证断言（`ghost` 租户只写旧表 → 必须 HIGH 且非零退出），
CLEAN/LOW/HIGH 三种结论由 `core/tests/test_legacy_write_probe.py` 6 项覆盖。

### 写视图也得有事务（决策 D17）

前面修 D16 时只看了"状态门槛"，没看"失败后留下什么"。补查发现建单路径
逐行改计数 + 逐行记账，但方法本身没有事务：

```
建两行明细，第 2 行记账抛错
-> 明细=0、流水=1、账本余额=5、计数 G1=(5,5) G2=(7,7)
```

凭空 12 件"在途货"，没有单据认领；而层1 对账不一定报错（两边一起动过）。
已给 7 个写方法加 `@transaction.atomic`；`core/tests/test_write_atomicity.py` 2 项守住
（变异：去掉装饰器 -> 红 1 项，报错信息直指"不应留下流水"）。
