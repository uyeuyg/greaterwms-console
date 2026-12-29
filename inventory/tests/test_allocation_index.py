"""预占表结构守卫：热路径依赖的“活跃行”部分索引不能被悄悄去掉。

背景（PG 实测，30 万行历史终态预占）：
- 只有原索引 (tenant, sku, state) 时：`allocated_qty` 中位 27ms，随历史线性增长；
- 换成部分索引 `(tenant, sku) WHERE state IN ('open','allocated')` 后：1.1ms，与历史无关。

这条索引不是“优化一下”，而是**让可用量查询不随历史变慢**的结构前提。
它很容易在后续重构中被当成“多余的索引”删掉（毕竟普通索引已经覆盖了同样的列），
所以用测试钉住：字段、条件、名字三者缺一不可。

为什么不用执行计划来测：空表与少量数据时 Planner 会选顺序扫描，
执行计划断言会随数据量变化而假红/假绿。结构测试是稳定的那一种。
"""

from django.test import TestCase

from inventory.models import StockAllocation


class AllocationActiveIndexTest(TestCase):
    def test_partial_index_exists_for_active_rows(self):
        indexes = {idx.name: idx for idx in StockAllocation._meta.indexes}
        self.assertIn(
            "idx_alloc_active", indexes,
            "缺少活跃预占部分索引：可用量查询会随历史终态行线性变慢"
            "（实测 10 万行 27ms，30 万行会更糟）",
        )

        idx = indexes["idx_alloc_active"]
        self.assertEqual(list(idx.fields), ["tenant_id", "sku_id"],
                         "索引列必须是 (tenant_id, sku_id)：查询条件正是这两列")

        condition = str(idx.condition)
        self.assertIn("state", condition, "部分索引必须带 state 条件，否则等于全量索引")
        self.assertIn("open", condition)
        self.assertIn("allocated", condition)
        self.assertNotIn("picked", condition,
                         "picked 已不占用可用量，不该进这个索引")

    def test_blocking_states_matches_index_condition(self):
        """索引条件与代码里的“阻塞态”定义必须一致。

        两处一旦漂移：索引不再覆盖查询真正要的行，性能会静默退化
        （查询仍然正确，只是慢——这类退化最难被发现）。
        """
        from inventory.models import BLOCKING_ALLOCATION_STATES

        indexes = {idx.name: idx for idx in StockAllocation._meta.indexes}
        condition = str(indexes["idx_alloc_active"].condition)
        for state in BLOCKING_ALLOCATION_STATES:
            self.assertIn(state, condition,
                          f"阻塞态 {state} 不在部分索引条件里，查询将退回全表过滤")
