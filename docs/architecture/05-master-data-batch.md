---
layer: L3
status: draft-for-review
date: 2026-12-11
depends_on: ["L2"]
---

# L3 主数据与批次层

## 1. 现状（证据）

- `goods/models.py`：全部为 `CharField(255)` 或 `FloatField`，**无一个外键**。
  分类/品牌/颜色/形状/规格/单位是独立 app（`goodsclass`/`goodsbrand`/`goodscolor`/`goodsshape`/`goodsspecs`/`goodsunit`），但商品表里只存**名称字符串**——改一个分类名，商品引用即断。
- 无批次、无效期、无序列号、无包装层级、无温区属性。
- `goods_cost`/`goods_price` 用 `FloatField`：金额用浮点，是明确的账务错误（应 `NUMERIC`/整数分）。
- `stock/models.py` 的 `StockBinModel` 只有 `bin_name + goods_code + qty`，没有批次维度 → 同一库位同 SKU 的不同批次无法区分。

**结论**：现有主数据只够"能录进去"，不够"能追溯"。医药 GSP、食品 FEFO、电子序列号三条行业准入线全部过不去。

## 2. 目标模型

### 2.1 SKU 与主数据（保持兼容，逐步收敛）

```sql
CREATE TABLE sku (
    id             BIGSERIAL PRIMARY KEY,
    tenant_id      VARCHAR(64) NOT NULL,
    sku_code       VARCHAR(64) NOT NULL,       -- 对应旧 goods_code
    name           VARCHAR(255) NOT NULL,
    class_id       BIGINT      NULL,           -- 分类树，替代字符串
    brand_id       BIGINT      NULL,
    base_uom_id    BIGINT      NOT NULL,       -- 基本计量单位
    batch_managed  BOOLEAN     NOT NULL DEFAULT false,
    serial_managed BOOLEAN     NOT NULL DEFAULT false,
    shelf_life_days INTEGER    NULL,           -- 保质期天数，用于入库推算失效日
    min_shelf_life_days INTEGER NULL,          -- 剩余效期低于此值禁入
    storage_condition VARCHAR(16) NULL,        -- AMB/COLD/FROZEN/HAZMAT（预留 GSP）
    net_weight     NUMERIC(18,6) NOT NULL DEFAULT 0,
    gross_weight   NUMERIC(18,6) NOT NULL DEFAULT 0,
    volume         NUMERIC(18,6) NOT NULL DEFAULT 0,
    standard_cost  NUMERIC(18,4) NOT NULL DEFAULT 0,   -- 金额不用浮点
    list_price     NUMERIC(18,4) NOT NULL DEFAULT 0,
    is_active      BOOLEAN     NOT NULL DEFAULT true,
    UNIQUE (tenant_id, sku_code)
);
```

- `batch_managed` / `serial_managed` 是**行业开关**：制造业一般 `batch=false`，接入医药/食品时打开，不改表结构。
- 所有数量在库存域用 **基本单位的整数**；包装换算在 `uom_conversion` 里做，绝不在数量字段里存小数（浮点会累积误差）。

### 2.2 批次与序列号

```sql
CREATE TABLE sku_batch (
    id              BIGSERIAL PRIMARY KEY,
    tenant_id       VARCHAR(64) NOT NULL,
    sku_id          BIGINT      NOT NULL,
    batch_no        VARCHAR(64) NOT NULL,      -- 供应商批号或内部批号
    supplier_lot    VARCHAR(64) NULL,
    mfg_date        DATE        NULL,
    exp_date        DATE        NULL,          -- 失效日期（FEFO 依据）
    qc_state        VARCHAR(16) NOT NULL DEFAULT 'PENDING',  -- PENDING/PASSED/REJECTED
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, sku_id, batch_no)
);
CREATE INDEX ON sku_batch (tenant_id, sku_id, exp_date);

CREATE TABLE serial_unit (
    id          BIGSERIAL PRIMARY KEY,
    tenant_id   VARCHAR(64) NOT NULL,
    sku_id      BIGINT      NOT NULL,
    batch_id    BIGINT      NULL,
    serial_no   VARCHAR(128) NOT NULL,
    bin_id      BIGINT      NULL,
    state       VARCHAR(16) NOT NULL,          -- IN_STOCK/SHIPPED/RETURNED/SCRAPPED
    UNIQUE (tenant_id, sku_id, serial_no)
);
```

`exp_date` 允许为空：无保质期物料（螺丝、包材）不填，FEFO 自动退化为 FIFO。

## 3. 关键策略

### 3.1 FEFO 选批（出库分配）

顺序（每一步都是确定性排序，禁止"数据库默认顺序"）：

1. `qc_state = PASSED`（未检/不合格批次不参与可用库存）
2. `exp_date ASC NULLS LAST`（无失效期排最后）
3. 同效期按 `created_at ASC`（先进先出兜底）
4. 同批次内按库位拣货优先级（`bin.pick_priority`，L2 已有库位维度）

跨批次拆分：一行需求可被拆成多条 `stock_allocation`，每条带 `batch_id` + `bin_id`。**分配是纯计算，不改库存**；真正的扣减发生在拣货确认时（`stock_move` 负数）。

### 3.2 效期规则

| 规则 | 触发点 | 动作 |
|---|---|---|
| 禁入 | 收货上架 | 剩余效期 < `min_shelf_life_days` → 拒绝，或强制转 `INSPECT` 并记录原因 |
| 禁出 | 分配 | `exp_date < today` → 自动转 `HOLD`，不参与分配 |
| 预警 | 每日任务 | 距失效 N 天（默认 30/7）生成预警任务 |
| 冻结 | 质检不合格 | `qc_state=REJECTED` → 批次整体转 `HOLD`，禁止拣货 |

负库存不允许（承接 L2 §6-3），过期库存也不允许"负负得正"地出掉。

### 3.3 单位换算

```sql
CREATE TABLE uom_conversion (
    tenant_id     VARCHAR(64) NOT NULL,
    sku_id        BIGINT      NOT NULL,
    from_uom_id   BIGINT      NOT NULL,
    to_uom_id     BIGINT      NOT NULL,
    factor        NUMERIC(18,6) NOT NULL,      -- 1 from = factor to
    UNIQUE (tenant_id, sku_id, from_uom_id, to_uom_id)
);
```

换算必须可逆校验（A→B × B→A = 1），且只在**入口/出口**换算，库内永远存基本单位。

## 4. 迁移路径

1. `goods` 表保留为兼容视图（`CREATE VIEW goods_compat AS SELECT ... FROM sku`），旧代码读不致崩。
2. `sku_batch`/`serial_unit` **全部可空**：不启用批次的租户，存量数据零迁移成本。
3. 存量 `stockbin` 行 `batch_id = NULL`，视为"无批次库存"，与启用批次后的新数据共存（同库位同 SKU 允许 `batch_id IS NULL` 与具体批次并存，用 `NULLS NOT DISTINCT` 的唯一索引区分）。
4. 分类/品牌等字符串字段：先建立映射表，再双写，再切外键，最后删字符串列。**不要一次性删**。

## 5. 验收

1. 同 SKU 两批次（效期 2027-01 / 2027-06），需求 60，库存各 50 → 分配结果必须 50（早批）+10（晚批），顺序正确。
2. 过期批次：分配时被排除，且自动转 `HOLD`。
3. 剩余效期不足：收货被拒，错误码可区分"效期不足"与"其他校验失败"。
4. 追溯：给一个序列号，能正向查（在哪、卖给谁）与反向查（来自哪张 ASN、哪个供应商批号），≤ 2 次查询。
5. 单位换算：1 箱 = 12 件，入 1 箱后库存显示 12 件；换算不可逆配置在保存时被拒。

## 6. 待你确认

1. 首个行业场景是否需要**批次管理**（制造业常见"不做批次"，但电子元器件/食品必须做）。这决定 L3 是否立刻进入实施。
2. 计量单位是否需要多单位（箱/托盘/散件）同时展示，还是只存基本单位、界面换算。
3. 是否需要"库位容量/承重"约束（`binsize` 现有字段很弱），若需要，放在 L3 之后单独一层做。
