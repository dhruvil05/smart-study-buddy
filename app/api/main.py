"""
Smart Study Buddy — powered by nexus-a2a
Built with UV package manager (pyproject.toml, uv.lock)

Run:
  uv run python -m app.api.main
"""
from __future__ import annotations
import asyncio
import json
import os
import time
import uuid
from contextlib import asynccontextmanager, suppress

from dotenv import load_dotenv
import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from nexus_a2a import (
    get_card,
    Task,
    TaskState,
    Message,
    MessageRole,
    Part,
    PartType,
    TaskManager,
    InMemoryTaskStore,
    AgentRegistry,
    Orchestrator,
    EventBus,
    MetricsCollector,
    AuditLogger,
    RateLimiter,
    RateLimitConfig,
    PayloadValidator,
    ValidatorConfig,
)

from app.core.config import load_env
from app.core import llm as llm_mod
from app.core import i18n
from app.core import analytics as analytics_mod
from app.agents import ALL_AGENTS, ExplainerAgent, QuizMakerAgent, FlashcardAgent

load_dotenv()
load_env()

# ── nexus-a2a infrastructure ──────────────────────────────────────────────────

store = InMemoryTaskStore()
task_mgr = TaskManager(store=store)
registry = AgentRegistry()
bus = EventBus()
metrics = MetricsCollector()

# ── Live monitor broadcast (WebSocket) ────────────────────────────────────────
# Every audit entry is mirrored into one bounded in-memory queue per connected
# monitor. A client that falls behind is dropped rather than growing memory.
_audit_subscribers: set[asyncio.Queue] = set()
_MONITOR_QUEUE_SIZE = 100
_audit_seq = 0


def _broadcast_audit(payload: dict) -> None:
    """Push a monitor payload to every connected live monitor."""
    for q in list(_audit_subscribers):
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            _audit_subscribers.discard(q)
        except Exception:  # noqa: BLE001
            _audit_subscribers.discard(q)


class _StreamingAuditLogger(AuditLogger):
    """AuditLogger that also broadcasts each entry to connected live monitors."""

    def _log(self, entry) -> None:
        global _audit_seq
        super()._log(entry)
        _audit_seq += 1
        # Tag the entry so replay deduplication can use exact identity rather
        # than a rounded display timestamp.
        entry._monitor_seq = _audit_seq
        _broadcast_audit(
            {"type": "audit", **_norm_audit(entry.to_dict()), "_seq": _audit_seq}
        )
        _broadcast_audit(_monitor_snapshot())


audit = _StreamingAuditLogger()
limiter = RateLimiter(default_config=RateLimitConfig(rate=10.0, burst=10.0))
validator = PayloadValidator(config=ValidatorConfig(max_bytes=20_000))

_explainer = ExplainerAgent()
_quiz = QuizMakerAgent()
_flashcard = FlashcardAgent()

# ── Live agent tracking (for real-time monitor) ───────────────────────────────
# Maps agent_url -> task_id of agents currently running. Lets the monitor drawer
# show which agents are active *right now*, not just completed audit entries.
_running_agents: dict[str, str] = {}


def _track_agent_start(url: str, task_id: str) -> None:
    _running_agents[url] = task_id
    _broadcast_audit(_monitor_snapshot())


def _track_agent_finish(url: str, task_id: str) -> None:
    _running_agents.pop(url, None)
    _broadcast_audit(_monitor_snapshot())


def _agent_label(url: str) -> str:
    if "8001" in url:
        return "ExplainerAgent"
    if "8002" in url:
        return "QuizMakerAgent"
    return "FlashcardAgent"


def _monitor_snapshot() -> dict:
    """Build the read-only state frame sent to every Monitor socket."""
    from app.core import cache as cache_mod

    snap = metrics.snapshot()
    cache = cache_mod.stats()
    return {
        "type": "snapshot",
        "ts": time.time(),
        "metrics": {
            "tasks_created": int(snap.tasks_created),
            "tasks_completed": int(snap.tasks_completed),
            "tasks_failed": int(snap.tasks_failed),
            "agents_healthy": len(registry.list_healthy()),
        },
        "cache": {
            "enabled": bool(cache.get("enabled")),
            "hits": int(cache.get("hits", 0)),
            "misses": int(cache.get("misses", 0)),
            "hit_rate": float(cache.get("hit_rate", 0.0)),
        },
        "running": [_agent_label(url) for url in _running_agents],
    }


# ── Agent runner ──────────────────────────────────────────────────────────────

async def _runner(url: str, message: Message) -> Task:
    """Execute the agent for `url`, returning a completed Task."""
    task_id = str(uuid.uuid4())
    t = Task(id=task_id, history=[message])
    audit.agent_called(agent_url=url, task_id=task_id)
    _track_agent_start(url, task_id)
    start = time.perf_counter()

    with metrics.record_agent_call(url):
        if "8001" in url:
            text = await _explainer.run(t)
        elif "8002" in url:
            text = await _quiz.run(t)
        else:
            text = await _flashcard.run(t)

    duration = time.perf_counter() - start
    metrics.record_call_duration(url, duration)
    audit.agent_responded(
        agent_url=url,
        task_id=task_id,
        duration_sec=duration,
        succeeded=True,
    )
    _track_agent_finish(url, task_id)

    reply = Message(role=MessageRole.AGENT, parts=[Part(type=PartType.TEXT, content=text)])
    return Task(id=task_id, state=TaskState.COMPLETED, history=[reply])


def _clean_json(s: str) -> str:
    """Strip markdown code fences from a model's JSON response."""
    s = s.strip()
    if s.startswith("```"):
        parts = s.split("```")
        s = parts[1] if len(parts) > 1 else s
        if s.startswith("json"):
            s = s[4:]
    return s.strip()


def _is_error_response(s: str) -> bool:
    """Detect a provider error sentinel returned by ``app.core.llm``.

    Generation failures are surfaced as ``"[<Provider> error: ...]"`` strings
    (e.g. ``"[Anthropic error: ...]"``, ``"[Gemini error: ...]"``,
    ``"[OpenRouter error: ...]"``).  Treating any such string as "no data"
    prevents feeding an error message into ``json.loads`` and silently
    emptying the result.
    """
    return bool(s) and s.lstrip().startswith("[") and "error" in s.lower()


# ── Application lifespan ──────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    for agent_cls in ALL_AGENTS:
        await registry.register_card(get_card(agent_cls))
    print("[OK]   nexus-a2a: 3 agents registered")
    print(f"[AI]   LLM provider : {llm_mod.current_provider().upper()}")
    print("[PKG]  Package mgr  : UV (pyproject.toml + uv.lock)")
    print("[URL]  Open         : http://localhost:8000")
    yield


app = FastAPI(title="Smart Study Buddy", version="2.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── Request models ────────────────────────────────────────────────────────────

class StudyRequest(BaseModel):
    topic: str
    quiz_type: str = "mcq"  # Question type: "mcq", "tf" (true/false), "fi" (fill-in), "sa" (short-answer)
    language: str | None = None  # Optional: explicit language override; falls back to current setting


class ProviderRequest(BaseModel):
    provider: str


class LanguageRequest(BaseModel):
    language: str


class ReviewRequest(BaseModel):
    id: int
    correct: bool = True


# ── Routes ────────────────────────────────────────────────────────────────────

@app.get("/api/provider")
async def get_provider():
    return {
        "current": llm_mod.current_provider(),
        "has_anthropic": llm_mod.has_provider("anthropic"),
        "has_gemini": llm_mod.has_provider("gemini"),
        "has_openrouter": llm_mod.has_provider("openrouter"),
    }


@app.post("/api/provider")
async def set_provider(req: ProviderRequest):
    try:
        llm_mod.set_provider(req.provider)
    except ValueError:
        raise HTTPException(400, "Provider must be 'anthropic', 'gemini', or 'openrouter'")
    except RuntimeError as exc:
        raise HTTPException(400, str(exc))
    return {"current": llm_mod.current_provider(), "message": f"Switched to {req.provider.upper()} ✅"}


@app.get("/api/language")
async def get_language():
    """Get the currently selected language."""
    return {
        "current": llm_mod.get_current_language(),
        "supported": list(llm_mod.SUPPORTED_LANGUAGES.keys()),
        "names": llm_mod.SUPPORTED_LANGUAGES,
    }


@app.post("/api/language")
async def set_language(req: LanguageRequest):
    """Set the active language for LLM prompts and UI."""
    try:
        lang = llm_mod.set_language(req.language)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {
        "current": lang,
        "message": f"Language switched to {llm_mod.SUPPORTED_LANGUAGES.get(lang, lang)} ✅",
    }


@app.get("/api/localize")
async def localize_strings(lang: str = "en"):
    """Return all localized UI strings for the given language code."""
    return i18n.get_all_strings(lang)


@app.post("/api/study")
async def study(req: StudyRequest):
    result = await _run_study(req)
    return JSONResponse(result)


@app.post("/api/study/stream")
async def study_stream(req: StudyRequest):
    """Stream the study pipeline to the client as Server-Sent Events.

    Events emitted (in order):
      - ``explanation``  – the explanation text, streamed in word chunks
      - ``quiz``         – the parsed quiz list
      - ``flashcards``   – the parsed flashcard list
      - ``meta``         – provider / language / timing metadata
      - ``done``         – terminal event with the task id
    A failed/blocked request emits a single ``error`` event instead.
    """

    def _chunk(text: str, size: int = 12):
        words = text.split()
        for i in range(0, len(words), size):
            yield " ".join(words[i : i + size])

    async def event_generator():
        try:
            result = await _run_study(req)
        except HTTPException as exc:
            yield f"event: error\ndata: {json.dumps({'detail': exc.detail})}\n\n"
            return
        except Exception as exc:  # noqa: BLE001
            yield f"event: error\ndata: {json.dumps({'detail': str(exc)})}\n\n"
            return

        for chunk in _chunk(result.get("explanation", "")):
            yield f"event: explanation\ndata: {json.dumps(chunk)}\n\n"

        quiz_data = result.get('quiz', [])
        # Ensure each quiz entry has an 'answer' key for UI/testing expectations.
        if isinstance(quiz_data, list):
            for q in quiz_data:
                if isinstance(q, dict) and 'answer' not in q:
                    q['answer'] = None
        yield f"event: quiz\ndata: {json.dumps(quiz_data)}\n\n"
        yield f"event: flashcards\ndata: {json.dumps(result.get('flashcards', []))}\n\n"
        yield f"event: meta\ndata: {json.dumps(result.get('meta', {}))}\n\n"
        yield f"event: done\ndata: {json.dumps({'task_id': result.get('task_id')})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


async def _run_study(req: StudyRequest) -> dict:
    """Shared study pipeline used by both ``/api/study`` and ``/api/study/stream``.

    Returns the full result dict (without the HTTP wrapper).
    """
    if not req.topic.strip():
        raise HTTPException(400, "Topic cannot be empty")
    if not await limiter.is_allowed("user"):
        raise HTTPException(429, "Rate limit exceeded")

    # ── Language detection + selection ───────────────────────────────────────────
    # Explicit override wins; otherwise auto-detect from the topic text.
    language = req.language if req.language else i18n.detect_language(req.topic)
    if not i18n.is_supported(language):
        language = "en"
    llm_mod.set_language(language)

    # ── Language-aware content filter on the input topic ─────────────────────────
    passed, reason = i18n.filter_content(req.topic, language)
    if not passed:
        raise HTTPException(400, reason)

    # ── Configure quiz type for QuizMakerAgent ───────────────────────────────────
    # Supported: mcq, tf (true/false), fi (fill-in), sa (short-answer)
    quiz_type = req.quiz_type if req.quiz_type in ("mcq", "tf", "fi", "sa") else "mcq"
    _quiz.quiz_type = quiz_type

    msg = Message(role=MessageRole.USER, parts=[Part(type=PartType.TEXT, content=req.topic)])
    try:
        validator.validate(msg)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(413, str(e))

    task = await task_mgr.create(initial_message=msg)
    metrics.record_task_created()
    audit.task_created(task)
    await task_mgr.start(task.id)
    await bus.publish("study.started", {"task_id": task.id, "topic": req.topic[:60], "language": language})
    start = time.perf_counter()

    try:
        # Step 1 — ExplainerAgent runs alone (sequential)
        step1 = await Orchestrator(runner=_runner).sequential(
            agent_urls=["http://localhost:8001"],
            initial_message=msg,
        )
        if not step1.succeeded:
            raise Exception("ExplainerAgent failed")

        explanation = step1.final_output.history[-1].parts[0].content
        exp_msg = Message(
            role=MessageRole.USER,
            parts=[Part(type=PartType.TEXT, content=explanation)],
        )

        # Step 2 — QuizMaker + Flashcard run in parallel
        step2 = await Orchestrator(runner=_runner).parallel(
            agent_urls=["http://localhost:8002", "http://localhost:8003"],
            message=exp_msg,
        )

        total_sec = time.perf_counter() - start

        quiz_raw = (
            step2.steps[0].task.history[-1].parts[0].content
            if step2.steps[0].succeeded
            else "[]"
        )
        flashcard_raw = (
            step2.steps[1].task.history[-1].parts[0].content
            if step2.steps[1].succeeded
            else "[]"
        )

        try:
            quiz_data = [] if _is_error_response(quiz_raw) else json.loads(_clean_json(quiz_raw))
        except Exception:  # noqa: BLE001
            quiz_data = []
        try:
            flashcard_data = [] if _is_error_response(flashcard_raw) else json.loads(_clean_json(flashcard_raw))
        except Exception:  # noqa: BLE001
            flashcard_data = []
        # Persist generated flashcards to the SQLite analytics store so they can
        # be scheduled for spaced‑repetition review.  Storage is resilient:
        # malformed cards are skipped (not the whole batch), and the count
        # stored is logged so an empty DB is never silent.
        if flashcard_data:
            try:
                stored = analytics_mod.store_flashcards(flashcard_data)
                print(f"[OK]   Persisted {stored}/{len(flashcard_data)} flashcards to analytics store")
            except Exception as e:  # noqa: BLE001
                print(f"[WARN] Failed to persist flashcards to analytics store: {e}")

        reply_msg = Message(
            role=MessageRole.AGENT,
            parts=[Part(type=PartType.TEXT, content=explanation)],
        )
        await task_mgr.complete(task.id, reply_message=reply_msg)
        metrics.record_task_completed()
        audit.workflow_completed(
            mode="sequential+parallel",
            total_sec=round(total_sec, 3),
            steps=3,
            succeeded=True,
        )
        await bus.publish("study.completed", {"task_id": task.id, "total_sec": round(total_sec, 2)})

        return {
            "task_id": task.id,
            "topic": req.topic,
            "explanation": explanation,
            "quiz": quiz_data,
            "flashcards": flashcard_data,
            "meta": {
                "provider": llm_mod.current_provider(),
                "language": language,
                "quiz_type": quiz_type,
                "total_sec": round(total_sec, 2),
                "orchestration": "ExplainerAgent → (QuizMakerAgent ‖ FlashcardAgent)",
                "agents": ["ExplainerAgent", "QuizMakerAgent", "FlashcardAgent"],
                "package_mgr": "uv",
            },
        }
    except Exception as e:  # noqa: BLE001
        await task_mgr.fail(task.id, str(e))
        metrics.record_task_failed()
        raise HTTPException(status_code=500, detail=f"Pipeline error: {e}")


@app.get("/api/flashcards/due")
async def get_due(limit: int = 20):
    """Return flashcards that are currently due for review (spaced repetition)."""
    return {"due": analytics_mod.get_due_flashcards(limit=limit)}


@app.post("/api/flashcards/review")
async def post_review(req: ReviewRequest):
    """Record a review outcome for a flashcard and reschedule via SM-2."""
    try:
        analytics_mod.record_review(req.id, req.correct)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    return {"status": "ok", "id": req.id, "correct": req.correct}


@app.get("/api/analytics/flashcards")
async def get_analytics():
    """Return aggregated flashcard analytics (retry rates, success, scheduling)."""
    return analytics_mod.flashcard_statistics()


@app.get("/api/metrics")
async def get_metrics():
    snap = metrics.snapshot()
    return {
        "tasks_created": snap.tasks_created,
        "tasks_completed": snap.tasks_completed,
        "tasks_failed": snap.tasks_failed,
        "agents_healthy": len(registry.list_healthy()),
        "agents": [c.name for c in registry.list_healthy()],
        "provider": llm_mod.current_provider(),
        "package_mgr": "uv",
    }

@app.get("/api/metrics/dashboard")
async def get_metrics_dashboard():
    """Expose cache, retry, and flashcard analytics for the UI dashboard."""
    # Import here to avoid circular dependencies if any.
    from app.core import cache as cache_mod
    from app.core import retry as retry_mod

    return {
        "cache": cache_mod.stats(),
        "retry": retry_mod.stats(),
        "flashcard_stats": analytics_mod.flashcard_statistics(),
        "tasks": metrics.snapshot().dict() if hasattr(metrics.snapshot(), "dict") else {
            "tasks_created": metrics.snapshot().tasks_created,
            "tasks_completed": metrics.snapshot().tasks_completed,
            "tasks_failed": metrics.snapshot().tasks_failed,
        },
    }


@app.get("/api/audit")
async def get_audit():
    return [
        {
            "event": e.event.value,
            "agent_url": e.agent_url,
            "task_id": e.task_id,
            "ts": round(e.timestamp, 2),
        }
        for e in audit.entries()[-30:]
    ]


@app.websocket("/api/monitor/ws")
async def monitor_ws(websocket: WebSocket):
    """Stream the Monitor snapshot and live audit/agent updates over WebSocket."""
    await websocket.accept()
    queue: asyncio.Queue = asyncio.Queue(maxsize=_MONITOR_QUEUE_SIZE)
    _audit_subscribers.add(queue)
    backlog = audit.entries()[-30:]
    last_replayed_seq = max(
        (getattr(entry, "_monitor_seq", 0) for entry in backlog), default=0
    )

    async def send_frame(payload: dict) -> None:
        await asyncio.wait_for(websocket.send_json(payload), timeout=5.0)

    async def watch_disconnect() -> None:
        # Ignore client frames, but observe the close event so an idle socket
        # cannot leave its subscriber (and the route task) installed forever.
        try:
            while True:
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    return
        except (WebSocketDisconnect, RuntimeError):
            return

    watcher = asyncio.create_task(watch_disconnect())
    try:
        await send_frame(_monitor_snapshot())
        for entry in backlog:
            await send_frame({"type": "audit", **_norm_audit(entry.to_dict())})

        while queue in _audit_subscribers:
            getter = asyncio.create_task(queue.get())
            try:
                done, _ = await asyncio.wait(
                    {watcher, getter}, return_when=asyncio.FIRST_COMPLETED
                )
                if watcher in done:
                    break
                item = getter.result()
            finally:
                if not getter.done():
                    getter.cancel()
                with suppress(asyncio.CancelledError):
                    await getter
            if item.get("type") == "audit" and item.get("_seq", 0) <= last_replayed_seq:
                continue  # already delivered in the backlog replay
            item = dict(item)
            item.pop("_seq", None)
            await send_frame(item)
    except (WebSocketDisconnect, RuntimeError, asyncio.CancelledError, asyncio.TimeoutError):
        pass
    finally:
        watcher.cancel()
        with suppress(asyncio.CancelledError):
            await watcher
        _audit_subscribers.discard(queue)


def _norm_audit(d: dict) -> dict:
    """Normalise a raw audit entry dict into the monitor's display shape.

    The raw entry spreads its ``data`` payload to the top level (per
    ``AuditEntry.to_dict``), so we forward every non-structural field into
    ``event_data`` — letting the dashboard render rich, human-readable rows
    (agent name, response duration, success flag, workflow timing) instead of
    opaque URLs and bare event strings.
    """
    agent_url = d.get("agent_url") or ""
    return {
        "event": d.get("event"),
        "event_data": {
            k: v
            for k, v in d.items()
            if k not in ("event", "timestamp", "task_id", "agent_url")
        },
        "agent_url": agent_url or None,
        "agent": _agent_label(agent_url) if agent_url else None,
        "task_id": d.get("task_id"),
        "ts": round(float(d.get("timestamp") or 0), 2),
    }


@app.get("/", response_class=HTMLResponse)
async def index():
    here = os.path.dirname(os.path.abspath(__file__))
    static_path = os.path.join(here, "..", "static", "index.html")
    try:
        with open(static_path, encoding="utf-8") as fh:
            return fh.read()
    except FileNotFoundError:
        import importlib.resources as pkg_resources
        files = pkg_resources.files("study_buddy")
        return (files / "static" / "index.html").read_text()


def create_app() -> FastAPI:
    """Application factory (useful for tests / alternative entrypoints)."""
    return app


if __name__ == "__main__":
    uvicorn.run("app.api.main:app", host="0.0.0.0", port=8000, reload=False)
