"""审计表的结构守卫：只存指纹、不存请求体；索引不重复。

两条都是"看起来无害、涨起来要命"的改动，所以钉住：

1. **不能加原始 payload 字段**。审计表每单 4 行左右、一年几十万行，
   若有人为了"方便排查"把整个 request.data 存进来，体积会从 150B/行 涨到不可控，
   还可能把客户信息、地址、备注沉进历史（这类数据一旦入库，很难说清该不该删）。
   现在存的是 sha256 指纹：能核对"是哪次请求"，不能还原内容。

2. **不要给 tenant_id / occurred_at 单独建索引**。生产代码只有两种查法：
   `(tenant_id, doc_type, doc_no)` 前缀查与 `tenant_id` 单列查，复合索引第一列就覆盖了；
   在 PostgreSQL 上 `db_index=True` 还会额外生成一个 `_like` 索引（代码里没有 startswith 查询）。
   实测 20 万行时这三条冗余索引占 6.8MB、插入慢 4%。

执行计划会随数据量变化而变，所以这里只做**结构断言**，不做 EXPLAIN 断言。
"""

from django.test import TestCase

from core.models import StateTransition


class StateTransitionSchemaTest(TestCase):
    def test_stores_hash_not_raw_payload(self):
        field_names = {f.name for f in StateTransition._meta.get_fields()}

        self.assertIn("payload_hash", field_names)
        self.assertEqual(StateTransition._meta.get_field("payload_hash").max_length, 64,
                         "指纹应为 sha256 十六进制长度；变长意味着它不再是哈希")

        forbidden = {"payload", "request_body", "data", "raw"}
        leaked = field_names & forbidden
        self.assertFalse(
            leaked,
            f"审计表不应保存原始请求体（发现字段：{leaked}）。"
            "需要排查时用 payload_hash 对齐日志，而不是把请求内容沉进历史。",
        )

    def test_no_redundant_single_column_indexes(self):
        single = [
            idx for idx in StateTransition._meta.indexes
            if len(idx.fields) == 1
        ]
        names = [idx.fields[0] for idx in single]
        self.assertNotIn("tenant_id", names,
                         "tenant_id 单列索引与复合索引首列重复；"
                         "PostgreSQL 上还会额外生成 _like 索引")
        self.assertNotIn("occurred_at", names,
                         "没有按时间范围查审计的入口，保留该索引只会拖慢写入")

    def test_composite_index_covers_query_prefix(self):
        composite = [
            idx for idx in StateTransition._meta.indexes
            if list(idx.fields)[:3] == ["tenant_id", "doc_type", "doc_no"]
        ]
        self.assertTrue(
            composite,
            "缺少 (tenant_id, doc_type, doc_no) 复合索引："
            "写入前算 seq 与追责链查询都靠它，退化成全表扫描后审计会越来越慢",
        )
