"""外发事件的行为测试。

重点不是"能存进去"，而是四个一旦错了就只能在生产里看出来的行为：
1. 同一条业务事实重复登记只产生一条（重试/双击是常态）；
2. 同一张单据的事件不并发投递（否则对端最终值取决于网络时序）；
3. 可重试的失败会留在队列并推迟，不可重试的失败直接判死；
4. 断网/停机之后积压的事件能被一次补投完，且不重复。
"""

from datetime import timedelta

from django.test import TestCase
from django.utils import timezone

from domain.outbox import (
    MAX_ATTEMPTS,
    OutboxState,
    build_idempotency_key,
    decide_after_failure,
    retry_delay_seconds,
    select_dispatchable,
)
from integration.models import OutboxEvent
from integration.ports import DeliveryResult, ErpPort
from integration.services import dispatch_pending, enqueue


class RecordingPort(ErpPort):
    """把收到的调用记下来，并可指定按哪种方式失败。"""

    source_name = "recording"

    def __init__(self, fail_mode=None):
        self.calls = []
        self.fail_mode = fail_mode

    def push_event(self, event_type, payload, idempotency_key):
        self.calls.append((event_type, payload, idempotency_key))
        if self.fail_mode == "retryable":
            return DeliveryResult(ok=False, retryable=True, error="connection reset")
        if self.fail_mode == "permanent":
            return DeliveryResult(ok=False, retryable=False, error="field mapping missing")
        if self.fail_mode == "raise":
            raise ConnectionError("portal unreachable")
        return DeliveryResult(ok=True)


class EnqueueTest(TestCase):
    def test_duplicate_enqueue_returns_same_event(self):
        """重试或前端双击会重复登记，绝不能变成两条事件（对端就会收到两次）。"""
        first = enqueue(
            tenant_id="t1", event_type="receipt.confirmed", aggregate_type="asn",
            aggregate_no="ASN-001", payload={"qty": 10},
        )
        second = enqueue(
            tenant_id="t1", event_type="receipt.confirmed", aggregate_type="asn",
            aggregate_no="ASN-001", payload={"qty": 10},
        )
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(OutboxEvent.objects.count(), 1)

    def test_different_version_creates_second_event(self):
        """同一单据的两次不同事实（入库、改量）不能互相顶掉。"""
        enqueue(tenant_id="t1", event_type="receipt.confirmed", aggregate_type="asn",
                aggregate_no="ASN-001", payload={"qty": 10}, aggregate_version=1)
        enqueue(tenant_id="t1", event_type="receipt.confirmed", aggregate_type="asn",
                aggregate_no="ASN-001", payload={"qty": 12}, aggregate_version=2)
        self.assertEqual(OutboxEvent.objects.count(), 2)

    def test_tenants_are_isolated(self):
        """两个租户用了同样的单据号是常态，幂等键不能跨租户撞在一起。"""
        enqueue(tenant_id="t1", event_type="receipt.confirmed", aggregate_type="asn",
                aggregate_no="ASN-001", payload={"qty": 1})
        enqueue(tenant_id="t2", event_type="receipt.confirmed", aggregate_type="asn",
                aggregate_no="ASN-001", payload={"qty": 1})
        self.assertEqual(OutboxEvent.objects.count(), 2)


class DispatchTest(TestCase):
    def _make(self, no, version=1, event_type="receipt.confirmed"):
        return enqueue(
            tenant_id="t1", event_type=event_type, aggregate_type="asn",
            aggregate_no=no, payload={"qty": 1}, aggregate_version=version,
        )

    def test_successful_dispatch_marks_sent(self):
        self._make("ASN-1")
        port = RecordingPort()
        stats = dispatch_pending("t1", port)

        self.assertEqual(stats["sent"], 1)
        self.assertEqual(len(port.calls), 1)
        event = OutboxEvent.objects.get()
        self.assertEqual(event.state, OutboxState.SENT.value)
        self.assertIsNotNone(event.sent_at)

    def test_second_dispatch_does_not_resend(self):
        """投过的不能再投：这是"对端出现两张单"的最常见来源。"""
        self._make("ASN-1")
        dispatch_pending("t1", RecordingPort())

        port2 = RecordingPort()
        stats = dispatch_pending("t1", port2)
        self.assertEqual(stats["attempted"], 0)
        self.assertEqual(port2.calls, [])

    def test_same_aggregate_is_serialized(self):
        """同一张单据的两条事件，一轮里只投最早那条。

        若同时投出，对端最终值取决于网络时序——这是最难复现的一类错。
        """
        self._make("ASN-1", version=1)
        self._make("ASN-1", version=2)
        port = RecordingPort()
        stats = dispatch_pending("t1", port)

        self.assertEqual(stats["sent"], 1)
        self.assertEqual(len(port.calls), 1)
        # 第二轮才轮到第二条
        stats2 = dispatch_pending("t1", port)
        self.assertEqual(stats2["sent"], 1)
        self.assertEqual(len(port.calls), 2)

    def test_different_aggregates_go_in_one_round(self):
        """不同单据互不阻塞，否则一批单据要投 N 轮。"""
        self._make("ASN-1")
        self._make("ASN-2")
        port = RecordingPort()
        stats = dispatch_pending("t1", port)
        self.assertEqual(stats["sent"], 2)

    def test_retryable_failure_schedules_retry(self):
        self._make("ASN-1")
        stats = dispatch_pending("t1", RecordingPort(fail_mode="retryable"))

        self.assertEqual(stats["failed"], 1)
        event = OutboxEvent.objects.get()
        self.assertEqual(event.state, OutboxState.FAILED.value)
        self.assertEqual(event.attempt, 1)
        self.assertIsNotNone(event.next_retry_at)
        # 失败期间不应被下一轮立刻重复取到
        port2 = RecordingPort()
        self.assertEqual(dispatch_pending("t1", port2)["attempted"], 0)

    def test_failed_event_is_dispatched_after_retry_time(self):
        """到期后必须能再投——否则一次抖动就把事件永久搁置。"""
        self._make("ASN-1")
        dispatch_pending("t1", RecordingPort(fail_mode="retryable"))

        later = timezone.now() + timedelta(minutes=5)
        port = RecordingPort()
        stats = dispatch_pending("t1", port, now=later)
        self.assertEqual(stats["sent"], 1)

    def test_permanent_failure_goes_dead_immediately(self):
        """不可重试的错（映射缺列、被对端拒绝）继续重试只会淹没真问题。"""
        self._make("ASN-1")
        stats = dispatch_pending("t1", RecordingPort(fail_mode="permanent"))

        self.assertEqual(stats["dead"], 1)
        event = OutboxEvent.objects.get()
        self.assertEqual(event.state, OutboxState.DEAD.value)
        self.assertIsNone(event.next_retry_at)
        self.assertTrue(event.dead_reason)

    def test_adapter_exception_is_retryable_not_dead(self):
        """网络异常以抛异常形式出现，不能因此判死。"""
        self._make("ASN-1")
        stats = dispatch_pending("t1", RecordingPort(fail_mode="raise"))

        self.assertEqual(stats["failed"], 1)
        event = OutboxEvent.objects.get()
        self.assertEqual(event.state, OutboxState.FAILED.value)
        self.assertIn("ConnectionError", event.last_error)

    def test_dead_event_does_not_block_later_events(self):
        """一条判死的事件不能把同单据的后续事件全部卡住。"""
        self._make("ASN-1", version=1)
        dispatch_pending("t1", RecordingPort(fail_mode="permanent"))
        self._make("ASN-1", version=2)

        port = RecordingPort()
        stats = dispatch_pending("t1", port)
        self.assertEqual(stats["sent"], 1, "后续事件应能继续投递")

    def test_backlog_after_outage_is_drained_without_duplicates(self):
        """停机期间积压的事件，恢复后要能一次补完且不重复。"""
        for i in range(8):
            self._make(f"ASN-{i}")
        # 停机期间投递全部异常
        dispatch_pending("t1", RecordingPort(fail_mode="raise"))

        later = timezone.now() + timedelta(minutes=10)
        port = RecordingPort()
        stats = dispatch_pending("t1", port, now=later, limit=100)

        self.assertEqual(stats["sent"], 8)
        self.assertEqual(OutboxEvent.objects.filter(state=OutboxState.SENT.value).count(), 8)
        keys = [c[2] for c in port.calls]
        self.assertEqual(len(keys), len(set(keys)), "同一幂等键不得投两次")

    def test_dispatch_is_tenant_scoped(self):
        """A 租户的投递器不能把 B 租户的事实推给他的 ERP。"""
        enqueue(tenant_id="t2", event_type="receipt.confirmed", aggregate_type="asn",
                aggregate_no="ASN-B", payload={"qty": 1})
        port = RecordingPort()
        dispatch_pending("t1", port)
        self.assertEqual(port.calls, [])


class DomainRuleTest(TestCase):
    def test_idempotency_key_is_stable_and_version_aware(self):
        a = build_idempotency_key("t1", "receipt.confirmed", "ASN-1", 1)
        b = build_idempotency_key("t1", "receipt.confirmed", "ASN-1", 1)
        c = build_idempotency_key("t1", "receipt.confirmed", "ASN-1", 2)
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)

    def test_delimiter_in_doc_no_does_not_collide(self):
        """单据号里出现分隔符时不能算出同一个键。"""
        a = build_idempotency_key("t1", "x|y", "A", 1)
        b = build_idempotency_key("t1", "x", "y|A", 1)
        self.assertNotEqual(a, b)

    def test_retry_delay_grows_then_caps(self):
        self.assertEqual(retry_delay_seconds(1), 1)
        self.assertEqual(retry_delay_seconds(2), 2)
        self.assertEqual(retry_delay_seconds(4), 8)
        self.assertEqual(retry_delay_seconds(30), 600, "必须封顶，否则恢复补投要等几小时")

    def test_attempt_cap_leads_to_dead(self):
        decision = decide_after_failure(attempt=MAX_ATTEMPTS, age_seconds=10, retryable=True)
        self.assertEqual(decision.state, OutboxState.DEAD.value)
        self.assertIsNone(decision.next_retry_at_seconds)

    def test_age_cap_leads_to_dead(self):
        """慢慢失败的事件不能永远占着队列。"""
        decision = decide_after_failure(attempt=1, age_seconds=25 * 3600, retryable=True)
        self.assertEqual(decision.state, OutboxState.DEAD.value)

    def test_select_dispatchable_skips_dead_and_keeps_one_per_aggregate(self):
        events = [
            {"aggregate_no": "A", "state": OutboxState.DEAD.value, "id": 1},
            {"aggregate_no": "A", "state": OutboxState.PENDING.value, "id": 2},
            {"aggregate_no": "B", "state": OutboxState.PENDING.value, "id": 3},
        ]
        picked = select_dispatchable(events)
        self.assertEqual([e["id"] for e in picked], [2, 3])
