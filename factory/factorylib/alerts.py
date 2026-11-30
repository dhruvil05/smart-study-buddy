"""Alerts when a job needs you, stops or ends.

Every alert is added to factory/jobs/_alerts/events.jsonl, which the dashboard
reads to show browser notifications. If a webhook is set (Slack, Discord or
anything that takes a JSON POST), the alert is also posted there.

The webhook lives in factory/jobs/_alerts/settings.json, on this machine only:
a webhook address is a secret, so it never goes into the committed config.json.
"""

import json
import os
import re
import time
import urllib.error
import urllib.request

from . import jobs, paths
from .files import atomic_write

SETTINGS = paths.ALERTS / "settings.json"
EVENTS_FILE = paths.ALERTS / "events.jsonl"
KEEP = 200  # events kept on disk

EVENTS = {
    "waiting": "A job needs you (merge, feedback or a decision)",
    "question": "Intake asked the issue's author a question",
    "stopped": "The runner stopped a job (an error to look at)",
    "merged": "A job was merged",
    "rejected": "A job was rejected",
}
DEFAULT_EVENTS = ["waiting", "question", "stopped", "merged"]
LOCAL = re.compile(r"^http://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?/")


def settings():
    try:
        data = json.loads(SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    events = data.get("events")
    return {"webhook": data.get("webhook") or "",
            "events": [e for e in events if e in EVENTS] if isinstance(events, list) else list(DEFAULT_EVENTS)}


def check_webhook(url):
    """None when the address can be used, else why not."""
    if not url:
        return None
    if len(url) > 2000 or any(c.isspace() for c in url):
        return "the webhook address must be one line without spaces"
    if not (url.startswith("https://") or LOCAL.match(url)):
        return "the webhook address must start with https://"
    return None


def save_settings(webhook, events):
    webhook = (webhook or "").strip()
    why = check_webhook(webhook)
    if why:
        raise ValueError(why)
    bad = [e for e in events if e not in EVENTS]
    if bad:
        raise ValueError(f"unknown alert events: {', '.join(bad)}")
    paths.ALERTS.mkdir(parents=True, exist_ok=True)
    atomic_write(SETTINGS, json.dumps({"webhook": webhook, "events": list(events)}, indent=2) + "\n")


def recent(limit=30):
    """The newest events, oldest first."""
    try:
        lines = EVENTS_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-limit:]:
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def _append(entry):
    paths.ALERTS.mkdir(parents=True, exist_ok=True)
    with open(EVENTS_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")
    try:
        lines = EVENTS_FILE.read_text(encoding="utf-8").splitlines()
        if len(lines) > KEEP * 2:
            atomic_write(EVENTS_FILE, "\n".join(lines[-KEEP:]) + "\n")
    except OSError:
        pass


def post(url, text, extra=None, timeout=5):
    """POST an alert; Slack reads `text`, Discord reads `content`. Returns None or why it failed."""
    body = json.dumps({"text": text, "content": text, **(extra or {})}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "auto-factory"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return None if 200 <= r.status < 300 else f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return f"HTTP {e.code}"
    except (urllib.error.URLError, OSError, ValueError) as e:
        return str(getattr(e, "reason", e))[:200]


def send(event, job, detail=""):
    """Record an alert about `job` and post it to the webhook when that event is switched on.
    Never raises: an alert must not stop the factory."""
    try:
        ref = f"#{job.get('issue')}" if job.get("issue") is not None else job.get("id", "")
        title = f"{ref} {job.get('title') or job.get('id', '')}".strip()
        text = f"{title}: {detail}" if detail else title
        entry = {"id": time.time_ns(), "at": jobs.now(), "event": event, "job": job.get("id"),
                 "title": title, "detail": detail, "text": text,
                 "url": job.get("pr_url") or job.get("issue_url")}
        _append(entry)
        s = settings()
        if s["webhook"] and event in s["events"] and not os.environ.get("FACTORY_NO_WEBHOOK"):
            why = post(s["webhook"], f"auto-factory · {text}" + (f"\n{entry['url']}" if entry["url"] else ""),
                       {"event": event, "job": entry["job"], "url": entry["url"]})
            if why:
                _append({**entry, "id": time.time_ns(), "event": "webhook-failed", "detail": why,
                         "text": f"Couldn't post the alert to the webhook: {why}"})
    except Exception:  # noqa: BLE001 - best effort, by design
        pass
