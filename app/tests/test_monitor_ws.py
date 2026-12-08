"""WebSocket contract tests for the read-only Monitor feed."""
from __future__ import annotations

import asyncio
import unittest

from fastapi.testclient import TestClient

from app.api import main as api_main


def _receive_until(ws, predicate, limit=80):
    for _ in range(limit):
        frame = ws.receive_json()
        if predicate(frame):
            return frame
    raise AssertionError("expected monitor frame was not received")


class MonitorWebSocketTests(unittest.TestCase):
    def setUp(self):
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


if __name__ == "__main__":
    unittest.main()
