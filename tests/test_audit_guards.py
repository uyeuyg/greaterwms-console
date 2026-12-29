"""审计记录的守卫测试：非法审计必须拒绝，不能"记了但记错"。

审计是事后追责的唯一依据。一条字段不全的记录比没有记录更糟——
它看起来像证据，实际上证明不了任何事。
"""

import unittest
from datetime import datetime

from domain.audit import TransitionFact, hash_payload as payload_hash


class PayloadHashTest(unittest.TestCase):
    def test_none_and_empty_bytes_equal(self):
        self.assertEqual(payload_hash(None), payload_hash(b""))

    def test_str_and_bytes_equal(self):
        self.assertEqual(payload_hash("abc"), payload_hash(b"abc"))

    def test_dict_is_stable_across_key_order(self):
        a = payload_hash({"b": 1, "a": 2})
        b = payload_hash({"a": 2, "b": 1})
        self.assertEqual(a, b, "键顺序不同不应产生不同指纹")

    def test_non_json_value_does_not_crash(self):
        class Weird:
            def __repr__(self):
                return "weird"

        h = payload_hash({"x": Weird()})
        self.assertEqual(len(h), 64, "无法序列化的值应降级为字符串而不是抛错")

    def test_length_is_sha256(self):
        self.assertEqual(len(payload_hash({"a": 1})), 64)


class TransitionFactGuardTest(unittest.TestCase):
    def _valid(self, **over):
        base = dict(
            tenant_id="t1", doc_type="dn", doc_no="DN-1", seq=1,
            event="release", from_state="pre_order", to_state="allocated",
            operator_id="u-1", payload_hash="0" * 64,
        )
        base.update(over)
        return TransitionFact(**base)

    def test_valid_record_accepted(self):
        rec = self._valid()
        self.assertEqual(rec.doc_no, "DN-1")

    def test_empty_tenant_rejected(self):
        with self.assertRaises(ValueError):
            self._valid(tenant_id="")

    def test_unknown_doc_type_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._valid(doc_type="invoice")
        self.assertIn("未知单据类型", str(ctx.exception))

    def test_empty_doc_no_rejected(self):
        with self.assertRaises(ValueError):
            self._valid(doc_no="")

    def test_seq_starts_at_one(self):
        with self.assertRaises(ValueError):
            self._valid(seq=0)

    def test_same_state_rejected(self):
        with self.assertRaises(ValueError):
            self._valid(from_state="allocated", to_state="allocated")

    def test_empty_event_rejected(self):
        with self.assertRaises(ValueError):
            self._valid(event="")

    def test_missing_operator_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._valid(operator_id="")
        self.assertIn("可追责", str(ctx.exception))

    def test_bad_hash_length_rejected(self):
        with self.assertRaises(ValueError):
            self._valid(payload_hash="abc")

    def test_as_row_includes_time_only_when_present(self):
        without = self._valid().as_row()
        self.assertNotIn("occurred_at", without)

        with_time = self._valid(occurred_at=datetime(2026, 12, 13, 1, 0)).as_row()
        self.assertIn("occurred_at", with_time)


if __name__ == "__main__":
    unittest.main()
