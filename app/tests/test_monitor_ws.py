"""WebSocket contract tests for the read-only Monitor feed."""
from __future__ import annotations

import asyncio
import unittest
from contextlib import suppress

from fastapi.testclient import TestClient
from nexus_a2a import AuditEntry, AuditEvent

from app.api import main as api_main


def _receive_until(ws, predicate, limit=80):
    for _ in range(limit):
        frame = ws.receive_json()
        if predicate(frame):
            return frame
    raise AssertionError("expected monitor frame was not received")


def _pending_queue_gets():
    current = asyncio.current_task()
    return [
        task
        for task in asyncio.all_tasks()
        if task is not current
        and not task.done()
        and getattr(task.get_coro(), "__qualname__", "").endswith("Queue.get")
    ]


class MonitorWebSocketTests(unittest.TestCase):
    def setUp(self):
        api_main.audit.clear()
        self.client = TestClient(api_main.app)

    def tearDown(self):
        self.client.close()

    def test_first_frame_is_current_snapshot(self):
        with self.client:
            expected_tasks = api_main.metrics.snapshot()
            expected_agents = api_main.registry.list_healthy()
            from app.core import cache as cache_mod

            expected_cache_stats = cache_mod.stats()
            expected_running = [api_main._agent_label(url) for url in api_main._running_agents]

            with self.client.websocket_connect("/api/monitor/ws") as ws:
                frame = ws.receive_json()

        self.assertEqual(frame["type"], "snapshot")
        self.assertIsInstance(frame["ts"], float)
        self.assertEqual(frame["running"], expected_running)
        self.assertEqual(
            frame["metrics"],
            {
                "tasks_created": int(expected_tasks.tasks_created),
                "tasks_completed": int(expected_tasks.tasks_completed),
                "tasks_failed": int(expected_tasks.tasks_failed),
                "agents_healthy": len(expected_agents),
            },
        )
        self.assertEqual(
            frame["cache"],
            {
                "enabled": bool(expected_cache_stats["enabled"]),
                "hits": int(expected_cache_stats["hits"]),
                "misses": int(expected_cache_stats["misses"]),
                "hit_rate": float(expected_cache_stats["hit_rate"]),
            },
        )

    def test_audit_and_running_agent_updates(self):
        task_id = "test-task"
        agent_url = "http://localhost:8001"
        try:
            with self.client:
                with self.client.websocket_connect("/api/monitor/ws") as ws:
                    self.assertEqual(ws.receive_json()["type"], "snapshot")

                    api_main.audit.agent_called(agent_url=agent_url, task_id=task_id)
                    audit_frame = _receive_until(
                        ws,
                        lambda frame: frame.get("type") == "audit"
                        and frame.get("event") == "agent_called"
                        and frame.get("task_id") == task_id,
                    )
                    self.assertEqual(audit_frame["agent"], "ExplainerAgent")

                    api_main._track_agent_start(agent_url, task_id)
                    snapshot = _receive_until(
                        ws,
                        lambda frame: frame.get("type") == "snapshot"
                        and "ExplainerAgent" in frame.get("running", []),
                    )
                    self.assertIsInstance(snapshot["metrics"]["tasks_created"], int)
        finally:
            api_main._track_agent_finish(agent_url, task_id)

    def test_disconnect_removes_bounded_subscriber(self):
        with self.client:
            baseline = len(api_main._audit_subscribers)
            with self.client.websocket_connect("/api/monitor/ws") as ws:
                ws.receive_json()
                self.assertEqual(len(api_main._audit_subscribers), baseline + 1)
                queue = next(iter(api_main._audit_subscribers))
                self.assertEqual(queue.maxsize, api_main._MONITOR_QUEUE_SIZE)
            self.assertEqual(len(api_main._audit_subscribers), baseline)

    def test_slow_subscriber_is_dropped(self):
        queue = asyncio.Queue(maxsize=1)
        queue.put_nowait({"type": "snapshot"})
        api_main._audit_subscribers.add(queue)
        try:
            api_main._broadcast_audit({"type": "audit", "event": "custom"})
            self.assertNotIn(queue, api_main._audit_subscribers)
        finally:
            api_main._audit_subscribers.discard(queue)

    def test_http_methods_cannot_use_monitor_socket(self):
        for method in ("post", "put", "patch", "delete"):
            response = getattr(self.client, method)("/api/monitor/ws")
            self.assertIn(response.status_code, (404, 405))

    def test_live_audit_is_not_dropped_when_ts_rounds_into_replay(self):
        base_ts = 1700000000.0109
        api_main.audit._log(
            AuditEntry(
                event=AuditEvent.CUSTOM,
                timestamp=base_ts,
                data={"custom_event": "backlog_marker"},
            )
        )
        with self.client:
            with self.client.websocket_connect("/api/monitor/ws") as ws:
                self.assertEqual(ws.receive_json()["type"], "snapshot")
                _receive_until(
                    ws,
                    lambda frame: frame.get("type") == "audit"
                    and frame.get("event_data", {}).get("custom_event")
                    == "backlog_marker",
                )

                api_main.audit._log(
                    AuditEntry(
                        event=AuditEvent.CUSTOM,
                        timestamp=base_ts + 0.0002,
                        data={"custom_event": "same_centisecond"},
                    )
                )
                frame = _receive_until(
                    ws,
                    lambda frame: frame.get("type") == "audit"
                    and frame.get("event_data", {}).get("custom_event")
                    == "same_centisecond",
                )
                self.assertNotIn("_seq", frame)


class MonitorIdleDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_close_removes_subscriber_without_audit_traffic(self):
        baseline = len(api_main._audit_subscribers)

        class IdleSocket:
            async def accept(self):
                return None

            async def send_json(self, payload):
                return None

            async def receive(self):
                return {"type": "websocket.disconnect", "code": 1000}

        task = asyncio.create_task(api_main.monitor_ws(IdleSocket()))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        self.assertTrue(task.done())
        self.assertFalse(task.cancelled())
        self.assertEqual(len(api_main._audit_subscribers), baseline)

    async def test_route_cancellation_cancels_pending_queue_get(self):
        baseline = len(api_main._audit_subscribers)

        class HangingSocket:
            async def accept(self):
                return None

            async def send_json(self, payload):
                return None

            async def receive(self):
                await asyncio.Event().wait()

        task = asyncio.create_task(api_main.monitor_ws(HangingSocket()))
        try:
            for _ in range(100):
                if api_main._audit_subscribers and _pending_queue_gets():
                    break
                await asyncio.sleep(0.01)
            self.assertEqual(len(api_main._audit_subscribers), baseline + 1)
            self.assertTrue(_pending_queue_gets())

            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

            self.assertEqual(len(api_main._audit_subscribers), baseline)
            self.assertEqual(_pending_queue_gets(), [])
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            for pending in _pending_queue_gets():
                pending.cancel()


if __name__ == "__main__":
    unittest.main()
