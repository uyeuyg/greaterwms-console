---
layer: L1
status: draft-for-review
date: 2026-12-11
depends_on: []
---

# L1 状态机层

## 1. 现状（证据）

- `asn_status` 取值 1–5，`dn_status` 取值 1–6，均为 `BigIntegerField`，无枚举、无 choices、无外键字典表。
  实测分布：ASN 赋值 1/2/3/4/5 各 6/3/3/8/8 处；DN 赋值 1–6 各 5/16/17/5/3/7 处（`grep -c` 统计）。
- 守卫写法为散落的 `if ... else raise APIException("This ASN Status Is Not 3")`，同一规则在多个 ViewSet 重复实现（`asn/views.py:138/429/552/610/651/719/822`）。
- **状态迁移同时改写数量计数器**，且负数被静默截断：
  `asn/views.py:540-541` → `if goods_qty_change.asn_stock < 0: goods_qty_change.asn_stock = 0`
  这是最危险的一处：账已经错了，系统选择把它抹平而不是报错。
- 无任何迁移审计：谁、何时、因何事件改了状态，无记录。

## 2. 状态语义（据代码归纳，非猜测）

**ASN（入库通知）**

| 码 | 状态键 | 语义 | 关键动作 | 计数桶变化 |
|---|---|---|---|---|
| 1 | `draft` | 新建，明细待确认 | 创建 | `asn_stock += qty`；确认时 `asn_stock -=`、`pre_load_stock +=` |
| 2 | `confirmed` | 已确认，待到货/待装 | 确认 ASN | `pre_load_stock → pre_sort_stock` |
| 3 | `arrived` | 已到货，待分拣 | 到货登记 | `pre_sort_stock → sorted_stock`（分拣完成） |
| 4 | `sorted` | 已分拣，待上架 | 分拣完成 | 上架时 `sorted_stock -=`，`onhand_stock +=`，按库位属性进 `can_order/hold/inspect/damage` |
| 5 | `closed` | 入库完成 | 上架完成 | 同上，且整单关闭 |
| 9 | `cancelled` | 已取消（旧系统无此状态） | 取消 | 仅限货物未实际移动前；货物到场后只能走差异/退货 |

事件：`confirm`（1→2）、`arrive`（2→3）、`sort`（3→4）、`putaway`（4→5）、`cancel`（1/2→9）

**DN（发货通知）**

| 码 | 状态键 | 语义 | 计数桶变化 |
|---|---|---|---|
| 1 | `pre_order` | 预订单（Pre Order） | `dn_stock +=`（占用） |
| 2 | `allocated` | 订单下达/已分配 | `can_order → ordered`，`dn_stock -=` |
| 3 | `picking` | 拣货中 | `ordered → pick`（含欠货 `back_order`） |
| 4 | `picked` | 已拣 | `pick → picked` |
| 5 | `shipped` | 已发运 | `picked →`（出库减） |
| 6 | `closed` | 完成/关闭 | 无 |
| 9 | `cancelled` | 已取消 | 仅限拣货开始前 |

事件：`release`（1→2）、`start_pick`（2→3）、`confirm_pick`（3→4）、`ship`（4→5）、`close`（5→6）、`cancel`（1/2→9）

> 这张表必须由你确认一次（`§6`）。语义判断错，后面的账本就全错。

## 3. 目标设计

### 3.1 枚举与迁移表（代码即规格）

```python
class AsnState(models.TextChoices):
    DRAFT = "draft"            # 1
    CONFIRMED = "confirmed"    # 2
    ARRIVED = "arrived"        # 3
    SORTED = "sorted"          # 4
    CLOSED = "closed"          # 5

ASN_TRANSITIONS = {
    (AsnState.DRAFT,     "confirm"):  AsnState.CONFIRMED,
    (AsnState.CONFIRMED, "arrive"):   AsnState.ARRIVED,
    (AsnState.ARRIVED,   "sort"):     AsnState.SORTED,
    (AsnState.SORTED,    "putaway"):  AsnState.CLOSED,
    (AsnState.DRAFT,     "cancel"):    AsnState.CANCELLED,
    ...
}
```

- 迁移只认 `(当前状态, 事件)` 二元组；表外组合抛 `IllegalTransition`。
- 事件名是业务语言（`confirm/arrive/sort/putaway`），不是 HTTP 动词，避免接口改名即改业务。
- 状态枚举**只在内部使用**；序列化输出仍为整数，保证前端零改动（见 `README §7 A6`）。

### 3.2 事务与审计

一次迁移 = 一个事务，内含三件事，要么全成要么全不成：

1. 校验迁移合法性；
2. 业务副作用（数量移动 / 单据字段）；
3. 写 `core_state_transition`（只追加，永不更新删除）。

```sql
CREATE TABLE core_state_transition (
    id            BIGSERIAL PRIMARY KEY,
    tenant_id     VARCHAR(64)  NOT NULL,
    doc_type      VARCHAR(16)  NOT NULL,   -- asn | dn | count | move
    doc_no        VARCHAR(64)  NOT NULL,
    seq           INTEGER      NOT NULL,   -- 单据内递增
    from_state    VARCHAR(32)  NOT NULL,
    to_state      VARCHAR(32)  NOT NULL,
    event         VARCHAR(32)  NOT NULL,
    operator_id   VARCHAR(64)  NOT NULL,
    payload_hash  CHAR(64)     NOT NULL,   -- 请求体 sha256，防事后抵赖
    occurred_at   TIMESTAMPTZ  NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, doc_type, doc_no, seq)
);
```

`seq` + 唯一约束保证并发下同一单据不会出现两条"同一序号"的迁移，天然发现重放。

### 3.3 DB 兜底

- `CHECK (asn_status IN (1,2,3,4,5,9))`（9 = 已取消），DN 同理。
- 这是第二道闸，不是第一道：**领域层负责正确，DB 层负责不可能**。

### 3.4 异常语义

| 异常 | HTTP | 说明 |
|---|---|---|
| `IllegalTransition` | 409 | 状态不允许该事件（含重复提交同一事件） |
| `PreconditionFailed` | 422 | 状态允许但业务前置不满足（如无明细、库位不存在） |
| `PermissionDenied` | 403 | 非本租户/无单据权限 |

不再用扁平 `APIException({"detail": "..."})`——前端无法区分"重试无害"与"操作非法"。

## 4. 迁移步骤

1. 建 `core_state_transition` 表；为 ASN/DN 加 CHECK 约束（现有数据先校验，违反者列出待人工确认，不自动改）。
2. 引入 `domain/machine.py`（纯 Python，无 Django 依赖）+ 单测。
3. ViewSet 逐个改为"解析事件 → 调 `DocumentService.apply_event()`"，**不改变 URL 与出参**。
4. 灰度：先改 ASN（5 状态、路径短），稳定后再改 DN（6 状态、含欠货分支）。
5. 删除散落的状态 if/else 与"负数截断"逻辑，改为抛 `PreconditionFailed`。

## 5. 验收

- 状态 × 事件全矩阵遍历：允许集全部通过，禁止集 100% 抛 `IllegalTransition`。
- 并发同一单据同一事件 10 次：`core_state_transition` 恰好 1 条，业务副作用恰好 1 次。
- 人为制造负库存场景：必须报错并回滚，不允许截断为 0。
- 审计可追溯：任意单据可列出完整状态轨迹（时间、操作人、事件）。

## 6. 实施进度（每次接线后更新）

| 动作 | 路径 | 状态 | 说明 |
|---|---|---|---|
| ASN 确认 1→2 | `POST /asn/preload/<pk>/` | ✅ 已接 | 事件 `confirm`；含审计与整单回滚 |
| ASN 到货 2→3 | `POST /asn/presort/<pk>/` | ✅ 已接 | 事件 `arrive`；库存桶 pre_load→pre_sort |
| ASN 分拣 3→4/5 | `POST|PUT /asn/sorted/` | ✅ 已接 | 事件 `sort`(+必要时 `putaway`)；规则抽到 `domain/sorting.py`，两段重复实现合一 |
| ASN 上架 4→5 | `POST /asn/movetobin/<pk>/`、`PUT /asn/movetobin/` | ✅ 已接 | 两段重复实现合并；账本转移 + 旧字段双写；明细全上架后单头 4→5（审计 `putaway`） |
| DN 下达/拣货/发货/关闭 | `dn/*` | ⏸ 未开始 | 7 个动作，按同一模式推进 |

**为什么 `sorted` 先抽取再接线**：它不只是改状态，还同时做三件有副作用的事——
调整单据成本、按实收数量重算缺口/溢余、以及在数量归零时**删除库存行**。
`create` 与 `update` 各有一份近乎相同的实现（约 70 行）。直接在外面套事务会把
两份错逻辑一起固化。实际顺序是：先把规则抽成 `domain/sorting.py` 的纯函数 `decide()`，
四支分支归并为一条公式并配单测，再用 `asn/services/sorting.py` 落库，最后接线。
净减少约 62 行重复代码，且"重复提交"从静默再跑一遍变成 409。

遗留：`putaway` 事件目前只在 `sorted` 内部自动触发（全部明细关闭时）；
独立的"上架"动作（`movetobin`）仍待接入，它与 L2 库存分账一起做。

## 7. 待你确认

1. `§2` 两张状态语义表是否符合你的业务理解（尤其 ASN 3/4 与 DN 5/6 的边界）。
2. 是否需要"取消"状态（`CANCELLED=9`）：现有代码没有，但业务上几乎必然需要。
3. 是否存在"部分收货/部分发货"：现有模型用明细行状态承载，是否要提升为整单状态（建议保持明细行级，整单状态由明细聚合，避免双重真相）。
