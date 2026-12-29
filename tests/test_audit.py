"""审计值对象与载荷指纹的测试。"""

import unittest
from datetime import datetime, timezone

from domain.audit import TransitionFact, hash_payload


class HashPayloadTest(unittest.TestCase):
    def test_key_order_does_not_change_hash(self):
        a = hash_payload({"b": 1, "a": 2})
        b = hash_payload({"a": 2, "b": 1})
        self.assertEqual(a, b)

    def test_different_values_differ(self):
        self.assertNotEqual(hash_payload({"a": 1}), hash_payload({"a": 2}))

    def test_unicode_is_stable(self):
        h1 = hash_payload({"goods_desc": "螺丝 M6"})
        h2 = hash_payload({"goods_desc": "螺丝 M6"})
        self.assertEqual(h1, h2)
        self.assertEqual(len(h1), 64)

    def test_none_and_empty_bytes(self):
        self.assertEqual(hash_payload(None), hash_payload(b""))
        self.assertEqual(hash_payload(None), hash_payload(""))


class TransitionFactTest(unittest.TestCase):
    def _fact(self, **overrides):
        base = dict(
            tenant_id="t1",
            doc_type="asn",
            doc_no="ASN-0001",
            seq=1,
            from_state="draft",
            to_state="confirmed",
            event="confirm",
            operator_id="u1",
            payload_hash="0" * 64,
        )
        base.update(overrides)
        return TransitionFact(**base)

    def test_valid_fact(self):
        f = self._fact()
        row = f.as_row()
        self.assertEqual(row["doc_no"], "ASN-0001")
        self.assertNotIn("occurred_at", row)

    def test_seq_starts_at_one(self):
        with self.assertRaisesRegex(ValueError, "seq"):
            self._fact(seq=0)

    def test_same_state_rejected(self):
        with self.assertRaisesRegex(ValueError, "相同"):
            self._fact(to_state="draft")

    def test_operator_required(self):
        with self.assertRaisesRegex(ValueError, "operator_id"):
            self._fact(operator_id="")

    def test_hash_length_enforced(self):
        with self.assertRaisesRegex(ValueError, "payload_hash"):
            self._fact(payload_hash="abcd")

    def test_unknown_doc_type_rejected(self):
        with self.assertRaisesRegex(ValueError, "单据类型"):
            self._fact(doc_type="po")

    def test_frozen(self):
        f = self._fact()
        with self.assertRaises(Exception):
            f.seq = 2  # type: ignore[misc]

    def test_occurred_at_included_when_set(self):
        f = self._fact(occurred_at=datetime(2026, 12, 11, tzinfo=timezone.utc))
        self.assertIn("occurred_at", f.as_row())


if __name__ == "__main__":
    unittest.main()
