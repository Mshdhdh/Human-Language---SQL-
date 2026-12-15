"""FastAPI server for Ask-SQL: Clarification Engine + Guarded SQLite Execution + Web UI."""
from __future__ import annotations

import logging
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

load_dotenv()

from .db import UnsafeSQL, get_schema_info, make_db, run_select  # noqa: E402
from .engine import InvalidClarificationAnswer, analyze, get_llm_config, repair_sql  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

STATIC_DIR = Path(__file__).resolve().parent / "static"
RESULT_LIMIT = 200


class SessionStore:
    """Thread-safe, bounded TTL in-memory session store (swap for Redis in production)."""

    def __init__(self, max_sessions: int = 500, ttl_seconds: int = 3600):
        self._max = max_sessions
        self._ttl = ttl_seconds
        self._data: OrderedDict[str, dict] = OrderedDict()
        self._lock = threading.RLock()

    def _evict_expired(self) -> None:
        now = time.time()
        expired = [k for k, v in self._data.items() if now - v["updated_at"] > self._ttl]
        for k in expired:
            del self._data[k]

    def create(self, question: str) -> str:
        with self._lock:
            self._evict_expired()
            while len(self._data) >= self._max:
                self._data.popitem(last=False)
            sid = uuid.uuid4().hex
            self._data[sid] = {
                "question": question,
                "answers": {},
                "history": [],
                "updated_at": time.time(),
            }
            return sid

    def get(self, sid: str) -> dict | None:
        with self._lock:
            self._evict_expired()
            item = self._data.get(sid)
            if item is not None:
                item["updated_at"] = time.time()
                self._data.move_to_end(sid)
            return item

    def __len__(self) -> int:
        with self._lock:
            self._evict_expired()
            return len(self._data)


app = FastAPI(
    title="Ask-SQL: Text-to-SQL with a Clarification Engine",
    description="Detects ambiguity before running SQL, asks targeted clarifications, and executes guarded read-only queries.",
    version="2.0.0",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

DB = make_db()
SESSIONS = SessionStore()

EXAMPLE_PROMPTS = [
    {
        "label": "Top products (Ambiguous)",
        "question": "Top products",
        "kind": "ambiguous",
        "hint": "Triggers metric & top-N clarification",
    },
    {
        "label": "Revenue recently (Vague time)",
        "question": "Show revenue recently",
        "kind": "ambiguous",
        "hint": "Triggers time range & date column clarification",
    },
    {
        "label": "Best customers last month",
        "question": "Who are our best customers last month?",
        "kind": "ambiguous",
        "hint": "Clarifies metric, N, and date column",
    },
    {
        "label": "Revenue by region (Clear)",
        "question": "Show revenue by region",
        "kind": "clear",
        "hint": "Runs immediately without asking",
    },
    {
        "label": "Top 5 products by units",
        "question": "Top 5 products by units sold",
        "kind": "clear",
        "hint": "Metric, entity, and N are all specified",
    },
    {
        "label": "Completed orders by category",
        "question": "Count completed orders by product category",
        "kind": "clear",
        "hint": "Unambiguous status + metric + grouping",
    },
]


class Ask(BaseModel):
    question: str = Field(..., min_length=1, max_length=1000)
    session_id: str | None = None


class Clarify(BaseModel):
    session_id: str = Field(..., min_length=1)
    answers: dict[str, str]


@app.get("/", include_in_schema=False)
def home():
    index_file = STATIC_DIR / "index.html"
    if index_file.exists():
        return FileResponse(index_file)
    return {"message": "Ask-SQL API is running. Visit /docs for Swagger UI."}


@app.get("/api/health")
def health():
    cfg = get_llm_config()
    return {
        "status": "ok",
        "provider": cfg["provider"],
        "model": cfg["model"],
        "active_sessions": len(SESSIONS),
    }


@app.get("/api/schema")
def schema():
    info = get_schema_info(DB)
    return {
        **info,
        "examples": EXAMPLE_PROMPTS,
    }


def _step(sid: str) -> dict:
    s = SESSIONS.get(sid)
    if s is None:
        raise HTTPException(404, "Unknown or expired session")

    today_iso = date.today().isoformat()
    try:
        out = analyze(s["question"], s["answers"], today_iso, history=s["history"])
    except InvalidClarificationAnswer as exc:
        raise HTTPException(400, str(exc)) from exc

    if out["status"] == "clarify":
        resp = {
            "session_id": sid,
            "status": "clarify",
            "questions": out["questions"],
            "mode": out.get("mode", "heuristic"),
            "provider": out.get("provider", "heuristic"),
            "model": out.get("model", "offline-heuristic"),
        }
        if "fallback_reason" in out:
            resp["fallback_reason"] = out["fallback_reason"]
        return resp

    sql = out["sql"]
    assumptions = list(out.get("assumptions", []))
    repaired = False

    t0 = time.perf_counter()
    try:
        cols, rows = run_select(DB, sql, limit=RESULT_LIMIT)
    except UnsafeSQL as exc:
        raise HTTPException(400, str(exc)) from exc
    except sqlite3.Error as exc:
        fixed = repair_sql(s["question"], s["answers"], sql, str(exc), today_iso)
        if not fixed:
            raise HTTPException(422, f"Generated SQL failed: {exc}") from exc
        sql = fixed["sql"]
        assumptions = list(fixed.get("assumptions", assumptions))
        repaired = True
        try:
            cols, rows = run_select(DB, sql, limit=RESULT_LIMIT)
        except UnsafeSQL as exc2:
            raise HTTPException(400, str(exc2)) from exc2
        except sqlite3.Error as exc2:
            raise HTTPException(422, f"Generated SQL failed after repair: {exc2}") from exc2
    elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)

    s["history"].append({
        "question": s["question"],
        "answers": dict(s["answers"]),
        "sql": sql,
        "assumptions": assumptions,
    })

    resp = {
        "session_id": sid,
        "status": "ready",
        "sql": sql,
        "assumptions": assumptions,
        "columns": cols,
        "rows": rows,
        "row_count": len(rows),
        "truncated": len(rows) >= RESULT_LIMIT,
        "execution_ms": elapsed_ms,
        "repaired": repaired,
        "mode": out.get("mode", "heuristic"),
        "provider": out.get("provider", "heuristic"),
        "model": out.get("model", "offline-heuristic"),
        "history_turns": len(s["history"]),
    }
    if "fallback_reason" in out:
        resp["fallback_reason"] = out["fallback_reason"]
    return resp


@app.post("/ask")
def ask(body: Ask):
    question = body.question.strip()
    if not question:
        raise HTTPException(422, "Question cannot be blank")

    if body.session_id:
        existing = SESSIONS.get(body.session_id)
        if existing is None:
            raise HTTPException(404, "Unknown or expired session")
        existing["question"] = question
        existing["answers"] = {}
        sid = body.session_id
    else:
        sid = SESSIONS.create(question)
    return _step(sid)


@app.post("/clarify")
def clarify(body: Clarify):
    s = SESSIONS.get(body.session_id)
    if s is None:
        raise HTTPException(404, "Unknown or expired session")
    s["answers"].update(body.answers)
    return _step(body.session_id)
