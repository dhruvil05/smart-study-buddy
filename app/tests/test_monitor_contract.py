"""Static contract tests for the Monitor drawer and its WebSocket client."""
from html.parser import HTMLParser
from pathlib import Path
import re
import unittest


INDEX_PATH = Path(__file__).resolve().parents[2] / "app" / "static" / "index.html"
REQUIRED_IDS = {
    "monitor-drawer",
    "monitor-resizer",
    "monitor-body",
    "monitor-stale",
    "monitor-conn",
    "monitor-conn-text",
    "monitor-agents",
    "metrics-grid-live",
    "cache-grid-live",
    "audit-log-live",
}


class _IdParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.ids = []
        self.attributes = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.append(attrs["id"])
            self.attributes[attrs["id"]] = attrs

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


class MonitorContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = INDEX_PATH.read_text(encoding="utf-8")
        cls.parser = _IdParser()
        cls.parser.feed(cls.source)

    def test_required_monitor_ids_are_present_once(self):
        for element_id in REQUIRED_IDS:
            self.assertEqual(
                self.parser.ids.count(element_id),
                1,
                f"expected exactly one id={element_id!r}",
            )

    def test_client_uses_one_websocket_and_no_polling_fallback(self):
        self.assertIn("/api/monitor/ws", self.source)
        self.assertEqual(self.source.count("new WebSocket"), 1)
        self.assertNotIn("EventSource", self.source)
        self.assertNotIn("/api/audit/stream", self.source)
        self.assertNotIn("updateMonitorMetrics", self.source)
        self.assertIsNone(re.search(r"fetch\(\s*['\"]/api/metrics", self.source))

    def test_console_hierarchy_and_accessible_connection_status(self):
        monitor_attrs = self.parser.attributes["monitor-conn"]
        self.assertEqual(monitor_attrs.get("role"), "status")
        self.assertEqual(monitor_attrs.get("aria-live"), "polite")
        self.assertIn("mon-cache-grid", self.source)
        self.assertNotIn("mon-stats-4", self.source)
        for label in ("Live now", "Pipeline", "Cache", "Audit log"):
            self.assertIn(label, self.source)


if __name__ == "__main__":
    unittest.main()
