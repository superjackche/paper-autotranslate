import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from admission import AdmissionGate
from model_fallback import ModelRouter, chat_models


class AdmissionTests(unittest.TestCase):
    def test_multiple_documents_share_concurrency_and_start_rate(self):
        gate = AdmissionGate(3, 1, 30, 0, 10)
        lock = threading.Lock()
        starts, active, peak = [], 0, 0

        def request(_):
            nonlocal active, peak
            gate.enter()
            with lock:
                starts.append(time.monotonic())
                active += 1
                peak = max(peak, active)
            time.sleep(0.12)
            with lock:
                active -= 1
            gate.leave(200, None, 0.12)

        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(request, range(12)))
        self.assertEqual(peak, 3)
        self.assertTrue(all(b-a >= 1/30-0.005 for a,b in zip(starts, starts[1:])))
        self.assertEqual(gate.snapshot()["completed"], 12)
        self.assertEqual(gate.snapshot()["active"], 0)

    def test_retry_after_blocks_new_requests_without_replaying_failure(self):
        gate = AdmissionGate(6, 2, 1000, 0, 2)
        gate.enter();gate.leave(429, "0.15", 0.01)
        self.assertEqual(gate.snapshot()["limit"], 3)
        started = time.monotonic()
        gate.enter()
        self.assertGreaterEqual(time.monotonic()-started, 0.13)
        gate.leave(200, None, 0)
        self.assertEqual(gate.snapshot()["admitted"], 2)
        self.assertEqual(gate.snapshot()["statuses"]["429"], 1)

    def test_repeated_timeouts_reduce_capacity_then_successes_restore_it(self):
        gate = AdmissionGate(6, 2, 10000, 0, 2)
        for status in (504, 504):
            gate.enter();gate.leave(status, None, 0)
        self.assertEqual(gate.snapshot()["limit"], 3)
        for status in (503, 503):
            gate.enter();gate.leave(status, None, 0)
        self.assertEqual(gate.snapshot()["limit"], 2)
        for _ in range(2):gate.enter();gate.leave(200, None, 0)
        self.assertEqual(gate.snapshot()["limit"], 3)

    def test_real_503_is_not_counted_as_admission_success(self):
        gate = AdmissionGate(6, 2, 1000, 0, 2)
        for _ in range(2):
            gate.enter();gate.leave(503, None, 0)
        self.assertEqual(gate.snapshot()["limit"], 3)
        self.assertEqual(gate.snapshot()["statuses"]["503"], 2)

    def test_invalid_budget_is_rejected(self):
        with self.assertRaises(ValueError):AdmissionGate(2, 3, 1, 0, 1)

    def test_local_block_does_not_count_as_upstream_success(self):
        gate = AdmissionGate(6, 2, 1000, 0, 2)
        gate.enter()
        gate.leave(None, None, 0)
        self.assertEqual(gate.snapshot()["completed"], 1)
        self.assertEqual(gate.snapshot()["statuses"], {})
        self.assertEqual(gate.snapshot()["limit"], 6)


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class FakeResponse:
    def __init__(self, payload=None, status=200):
        self.payload = payload
        self.status_code = status

    def json(self):
        return self.payload


class FakeClient:
    def __init__(self, *payloads):
        self.payloads = list(payloads)
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        value = self.payloads[min(self.calls - 1, len(self.payloads) - 1)]
        if isinstance(value, Exception):
            raise value
        return FakeResponse(value)


class ModelRouterTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.payload = {"data": [
            {"id": "Index-Translate-35B-A3B", "type": "chat"},
            {"id": "Index-Translate-9B", "type": "chat"},
            {"id": "Index-Translate-2B", "type": "chat"},
            {"id": "Index-Nailong-9B", "type": "chat"},
            {"id": "Index-Echo-S2TT-9B", "type": "audio"},
            {"id": "Index-Translate-Embedding", "type": "embedding"},
        ]}

    def router(self, client=None):
        return ModelRouter("http://upstream/v1", client or FakeClient(self.payload),
                           refresh_seconds=10, backoff_seconds=4, max_backoff_seconds=12,
                           clock=self.clock)

    def test_catalog_filters_and_preserves_upstream_order(self):
        models = chat_models(self.payload)
        self.assertEqual([item["id"] for item in models], [
            "Index-Translate-35B-A3B", "Index-Translate-9B", "Index-Translate-2B", "Index-Nailong-9B"])
        self.assertEqual(chat_models({"data": [{"id": "one"}, {"id": "one"}]})[0]["id"], "one")
        for payload in ({}, {"data": []}, {"data": [{"id": "audio", "type": "audio"}]}):
            with self.assertRaises(ValueError):
                chat_models(payload)

    def test_same_family_pinned_and_refreshes_new_fallbacks(self):
        updated = {"data": [{"id": "Index-Translate-70B"}, {"id": "Index-Translate-4B"}]}
        client = FakeClient(self.payload, self.payload, updated)
        router = self.router(client)
        router.start()
        self.assertEqual(router.attempt_order("Index-Translate-35B-A3B")[0],
                         ["Index-Translate-35B-A3B", "Index-Translate-9B", "Index-Translate-2B"])
        self.assertEqual(router.attempt_order("Index-Nailong-9B")[0], ["Index-Nailong-9B"])
        self.assertEqual(router.attempt_order("unparsed-model")[0], ["unparsed-model"])
        self.assertFalse(router.refresh_if_due())
        self.clock.now = 10
        self.assertTrue(router.refresh_if_due())
        self.assertEqual(client.calls, 2)
        self.assertTrue(router.refresh())
        self.assertEqual(router.attempt_order("Index-Translate-35B-A3B")[0],
                         ["Index-Translate-35B-A3B", "Index-Translate-4B"])
        self.assertEqual(router.attempt_order("Index-Translate-70B")[0], ["Index-Translate-70B", "Index-Translate-4B"])

    def test_failed_refresh_keeps_catalog_and_retries_after_interval(self):
        client = FakeClient(self.payload, OSError("network unavailable"), self.payload)
        router = self.router(client)
        self.assertTrue(router.refresh())
        self.clock.now = 20
        self.assertFalse(router.refresh_if_due())
        self.assertEqual(len(router.models()), 4)
        self.assertEqual(client.calls, 2)
        self.assertIn("OSError", router.snapshot()["refresh_error"])
        self.clock.now = 30
        self.assertTrue(router.refresh_if_due())
        self.assertIsNotNone(router.models())
        router.stop()

    def test_failure_backoff_recovers_priority_on_success(self):
        router = self.router()
        router.refresh()
        self.assertEqual(router.record_failure("Index-Translate-35B-A3B"), 4)
        self.assertEqual(router.record_failure("Index-Translate-35B-A3B"), 8)
        self.assertEqual(router.record_failure("Index-Translate-35B-A3B"), 12)
        self.assertEqual(router.attempt_order("Index-Translate-35B-A3B")[0],
                         ["Index-Translate-9B", "Index-Translate-2B"])
        self.clock.now = 12
        self.assertEqual(router.attempt_order("Index-Translate-35B-A3B")[0][0], "Index-Translate-35B-A3B")
        router.record_success("Index-Translate-35B-A3B")
        self.assertEqual(router.snapshot()["circuits"], {})
        self.assertEqual(router.attempt_order("Index-Translate-35B-A3B")[0][0], "Index-Translate-35B-A3B")

    def test_retry_after_and_vision_constraints(self):
        router = self.router(FakeClient({"data": [
            {"id": "Index-Translate-35B-A3B", "capabilities": {"vision": True}},
            {"id": "Index-Translate-9B"},
        ]}))
        router.refresh()
        router.record_failure("Index-Translate-35B-A3B", "60")
        self.assertEqual(router.snapshot()["circuits"]["Index-Translate-35B-A3B"]["retry_in_seconds"], 60)
        self.assertEqual(router.attempt_order("Index-Translate-35B-A3B", True)[0], [])
        self.assertEqual(router.attempt_order("Index-Translate-35B-A3B", False)[0], ["Index-Translate-9B"])

    def test_only_one_thread_probes_a_recovered_model(self):
        router = self.router()
        router.refresh()
        router.record_failure("Index-Translate-35B-A3B")
        self.assertFalse(router.reserve_probe("Index-Translate-35B-A3B"))
        self.clock.now = 4
        self.assertTrue(router.reserve_probe("Index-Translate-35B-A3B"))
        self.assertFalse(router.reserve_probe("Index-Translate-35B-A3B"))
        router.record_success("Index-Translate-35B-A3B")
        self.assertEqual(router.snapshot()["successes"]["Index-Translate-35B-A3B"], 1)
        router.record_failure("Index-Translate-35B-A3B")
        self.assertEqual(router.snapshot()["successes"]["Index-Translate-35B-A3B"], 0)
        self.clock.now += 4
        self.assertTrue(router.reserve_probe("Index-Translate-35B-A3B"))
        router.release_probe("Index-Translate-35B-A3B")


if __name__ == '__main__':
    unittest.main()
