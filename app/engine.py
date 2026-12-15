"""Clarification engine: decide whether a question is answerable, else ask.

Contract (same for the LLM path and the offline heuristic path):
    analyze(question, answers, today, history=None) ->
        {"status": "clarify", "questions": [{"id", "text", "options": [...]}], "mode": ..., "model": ...}
      | {"status": "ready",   "sql": "...", "assumptions": [...], "mode": ..., "model": ...}
`answers` maps question id -> the user's chosen/typed answer.
"""
from __future__ import annotations

import json
import logging
import os
import re
from datetime import date, timedelta
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from .db import SCHEMA

logger = logging.getLogger(__name__)

DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"
DEFAULT_GROQ_BASE_URL = "https://api.groq.com/openai/v1"
DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-4-5"

SYSTEM = """You are the clarification engine of a text-to-SQL system (SQLite).
Schema:
{schema}
Today is {today}.

Decide if the user's question can be answered with ONE unambiguous SQLite SELECT query.
Ask for clarification (max 2 questions, each with 2-4 short options) ONLY when any of these is unresolved:
- metric is undefined ("sales", "best", "top", "worst", "performance": revenue = SUM(quantity * price) vs units = SUM(quantity) vs order count = COUNT(*))
- time range is vague ("recent", "lately") — if NO time range is mentioned, do NOT ask; query all-time and state "All-time data" in "assumptions"
- which date column applies (order_date vs ship_date) ONLY when a time range IS given and the question doesn't specify ordered vs shipped
- ranking ("top", "best", "worst") without N or without the entity being ranked (product/customer/region/category)
- a term that maps to several columns or tables

Do NOT ask about orders.status unless the user mentions status/cancelled/pending; if unspecified, include all order statuses and list "Included all order statuses" in "assumptions".
Do NOT ask about things the question, conversation history, or earlier answers already settle.
Never guess silently: anything you assume (all-time range, order statuses included, revenue formula, sort order) MUST be listed in "assumptions".
For grouped queries, include ORDER BY on the metric (DESC, or ASC for worst/lowest).
If the user asks a follow-up question, build on the prior query context in Conversation history.

Respond with a single valid JSON object ONLY (no prose, no markdown fences):
{{"status":"clarify","questions":[{{"id":"snake_case","text":"...","options":["..."]}}]}}
or
{{"status":"ready","sql":"SELECT ...","assumptions":["..."]}}"""

REPAIR_SYSTEM = """You are a SQLite SQL repair assistant.
Schema:
{schema}
Today is {today}.

The previous SQLite query failed with an error. Fix it so it is a single valid, read-only SELECT (or WITH ... SELECT) query that answers the user's question accurately.
Respond with a single valid JSON object ONLY:
{{"sql":"SELECT ...","assumptions":["..."]}}"""


class InvalidClarificationAnswer(ValueError):
    """Raised when a user supplies an invalid or malformed clarification answer."""


class ClarifyQuestion(BaseModel):
    id: str = Field(..., min_length=1, max_length=64)
    text: str = Field(..., min_length=1, max_length=300)
    options: list[str] = Field(default_factory=list, max_length=6)


class ClarifyPayload(BaseModel):
    status: Literal["clarify"]
    questions: list[ClarifyQuestion] = Field(..., min_length=1, max_length=3)


class ReadyPayload(BaseModel):
    status: Literal["ready"]
    sql: str = Field(..., min_length=6)
    assumptions: list[str] = Field(default_factory=list)


class RepairPayload(BaseModel):
    sql: str = Field(..., min_length=6)
    assumptions: list[str] = Field(default_factory=list)


def get_llm_config() -> dict[str, str | None]:
    """Resolve the active LLM provider/model from environment variables."""
    groq_key = os.getenv("GROQ_API_KEY", "").strip()
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    anthropic_key = os.getenv("ANTHROPIC_API_KEY", "").strip()

    if groq_key:
        return {
            "provider": "groq",
            "api_key": groq_key,
            "base_url": os.getenv("ASKSQL_BASE_URL", DEFAULT_GROQ_BASE_URL).strip() or DEFAULT_GROQ_BASE_URL,
            "model": os.getenv("ASKSQL_MODEL", DEFAULT_GROQ_MODEL).strip() or DEFAULT_GROQ_MODEL,
        }
    if openai_key:
        return {
            "provider": "openai",
            "api_key": openai_key,
            "base_url": os.getenv("ASKSQL_BASE_URL", "").strip() or None,
            "model": os.getenv("ASKSQL_MODEL", DEFAULT_GROQ_MODEL).strip() or DEFAULT_GROQ_MODEL,
        }
    if anthropic_key:
        return {
            "provider": "anthropic",
            "api_key": anthropic_key,
            "base_url": None,
            "model": os.getenv("ASKSQL_MODEL", DEFAULT_ANTHROPIC_MODEL).strip() or DEFAULT_ANTHROPIC_MODEL,
        }
    return {
        "provider": "heuristic",
        "api_key": None,
        "base_url": None,
        "model": "offline-heuristic",
    }


def _extract_json(text: str) -> dict:
    """Extract and parse the first valid JSON object from LLM text output."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.I | re.S).strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # Scan for balanced {...} objects outside JSON strings
    start = -1
    depth = 0
    in_str = False
    escape = False
    for idx, ch in enumerate(cleaned):
        if escape:
            escape = False
            continue
        if ch == "\\" and in_str:
            escape = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            if depth == 0:
                start = idx
            depth += 1
        elif ch == "}" and depth > 0:
            depth -= 1
            if depth == 0 and start != -1:
                candidate = cleaned[start : idx + 1]
                try:
                    parsed = json.loads(candidate)
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    start = -1
    raise ValueError("No valid JSON object found in LLM response")


def _validate_engine_payload(raw: dict) -> dict:
    """Validate LLM JSON payload against the ClarifyPayload | ReadyPayload contract."""
    status = raw.get("status")
    if status == "clarify":
        return ClarifyPayload.model_validate(raw).model_dump()
    if status == "ready":
        return ReadyPayload.model_validate(raw).model_dump()
    raise ValidationError.from_exception_data(
        "EnginePayload",
        [{"type": "literal_error", "loc": ("status",), "input": status, "ctx": {"expected": "'clarify' or 'ready'"}}],
    )


def _format_user_prompt(question: str, answers: dict, history: list[dict] | None) -> str:
    parts = []
    if history:
        recent = history[-3:]
        hist_lines = [
            f"- Q: {h.get('question', '')} -> SQL: {h.get('sql', '')}"
            for h in recent
            if h.get("sql")
        ]
        if hist_lines:
            parts.append("Conversation history:\n" + "\n".join(hist_lines))
    parts.append(f"Question: {question}")
    parts.append(f"Clarifications so far: {json.dumps(answers)}")
    return "\n\n".join(parts)


def _call_openai_compat(cfg: dict[str, str | None], system_prompt: str, user_prompt: str) -> str:
    from openai import OpenAI

    client_kwargs: dict = {"api_key": cfg["api_key"]}
    if cfg["base_url"]:
        client_kwargs["base_url"] = cfg["base_url"]
    client = OpenAI(**client_kwargs)

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    try:
        resp = client.chat.completions.create(
            model=cfg["model"],
            messages=messages,
            temperature=0.1,
            max_tokens=1400,
            response_format={"type": "json_object"},
        )
    except Exception as exc:
        # Retry once without response_format if an OpenAI-compatible server rejects json_object
        if "response_format" in str(exc).lower():
            resp = client.chat.completions.create(
                model=cfg["model"],
                messages=messages,
                temperature=0.1,
                max_tokens=1400,
            )
        else:
            raise
    return resp.choices[0].message.content or ""


def _call_anthropic(cfg: dict[str, str | None], system_prompt: str, user_prompt: str) -> str:
    import anthropic

    client = anthropic.Anthropic(api_key=cfg["api_key"])
    msg = client.messages.create(
        model=cfg["model"],
        max_tokens=1000,
        system=system_prompt,
        messages=[{"role": "user", "content": user_prompt}],
    )
    return "".join(b.text for b in msg.content if b.type == "text")


def _invoke_llm(cfg: dict[str, str | None], system_prompt: str, user_prompt: str) -> str:
    if cfg["provider"] in ("groq", "openai"):
        return _call_openai_compat(cfg, system_prompt, user_prompt)
    if cfg["provider"] == "anthropic":
        return _call_anthropic(cfg, system_prompt, user_prompt)
    raise RuntimeError("No LLM provider configured")


def analyze(
    question: str,
    answers: dict,
    today: str,
    history: list[dict] | None = None,
    schema_text: str | None = None,
) -> dict:
    """Analyze a question and accumulated clarifications; return 'clarify' or 'ready'."""
    cfg = get_llm_config()
    active_schema = (schema_text or SCHEMA).strip()

    if cfg["provider"] != "heuristic":
        try:
            system_prompt = SYSTEM.format(schema=active_schema, today=today)
            user_prompt = _format_user_prompt(question, answers, history)
            raw_text = _invoke_llm(cfg, system_prompt, user_prompt)
            validated = _validate_engine_payload(_extract_json(raw_text))
            return {
                **validated,
                "mode": "llm",
                "provider": cfg["provider"],
                "model": cfg["model"],
            }
        except Exception as exc:
            logger.warning("LLM path (%s / %s) failed: %s; falling back to heuristic", cfg["provider"], cfg["model"], exc)
            out = _heuristic(question, answers, today)
            return {
                **out,
                "mode": "heuristic_fallback",
                "provider": "heuristic",
                "model": "offline-heuristic",
                "fallback_reason": str(exc),
            }

    out = _heuristic(question, answers, today)
    return {
        **out,
        "mode": "heuristic",
        "provider": "heuristic",
        "model": "offline-heuristic",
    }


def repair_sql(
    question: str,
    answers: dict,
    failed_sql: str,
    error_msg: str,
    today: str,
    schema_text: str | None = None,
) -> dict | None:
    """Attempt one LLM-based SQL repair after a SQLite execution error."""
    cfg = get_llm_config()
    if cfg["provider"] == "heuristic":
        return None

    active_schema = (schema_text or SCHEMA).strip()
    system_prompt = REPAIR_SYSTEM.format(schema=active_schema, today=today)
    user_prompt = (
        f"Question: {question}\n"
        f"Clarifications: {json.dumps(answers)}\n"
        f"Failed SQL:\n{failed_sql}\n\n"
        f"SQLite error: {error_msg}"
    )
    try:
        raw_text = _invoke_llm(cfg, system_prompt, user_prompt)
        parsed = RepairPayload.model_validate(_extract_json(raw_text))
        return parsed.model_dump()
    except Exception as exc:
        logger.warning("SQL repair failed: %s", exc)
        return None


# ---------------- offline fallback (also used by deterministic unit tests) ----------------
METRICS = {
    "Revenue (price x quantity)": "SUM(o.quantity * p.price)",
    "Units sold": "SUM(o.quantity)",
    "Number of orders": "COUNT(*)",
}
GROUPS = {
    "product": "p.name",
    "customer": "c.name",
    "region": "c.region",
    "category": "p.category",
}
TIMES = {
    "Last 30 days": "last_30_days",
    "Last 90 days": "last_90_days",
    "This year": "this_year",
    "Last month": "last_month",
}
DATE_COLS = {"order_date", "ship_date"}


def _build_time_clause(col: str, time_label: str, today_iso: str) -> str:
    today_dt = date.fromisoformat(today_iso)
    if time_label == "Last 30 days":
        start = (today_dt - timedelta(days=30)).isoformat()
        return f"{col} >= '{start}'"
    if time_label == "Last 90 days":
        start = (today_dt - timedelta(days=90)).isoformat()
        return f"{col} >= '{start}'"
    if time_label == "This year":
        start = today_dt.replace(month=1, day=1).isoformat()
        return f"{col} >= '{start}'"
    if time_label == "Last month":
        first_this_month = today_dt.replace(day=1)
        last_prev_month = first_this_month - timedelta(days=1)
        first_prev_month = last_prev_month.replace(day=1)
        return f"{col} >= '{first_prev_month.isoformat()}' AND {col} < '{first_this_month.isoformat()}'"
    raise InvalidClarificationAnswer(f"Unsupported time range: {time_label}")


def _heuristic(question: str, answers: dict, today: str) -> dict:
    q = question.lower()
    qs: list[dict] = []

    if "rank_by" in answers and answers["rank_by"] not in GROUPS:
        raise InvalidClarificationAnswer(f"Invalid rank_by option: {answers['rank_by']}")
    if "metric" in answers and answers["metric"] not in METRICS:
        raise InvalidClarificationAnswer(f"Invalid metric option: {answers['metric']}")
    if "date_col" in answers and answers["date_col"] not in DATE_COLS:
        raise InvalidClarificationAnswer(f"Invalid date_col option: {answers['date_col']}")
    if "time" in answers and answers["time"] not in TIMES:
        raise InvalidClarificationAnswer(f"Invalid time option: {answers['time']}")

    explicit_metric = re.search(r"\b(revenue|units|quantity|how many|count|number of)\b", q)
    if "metric" not in answers and not explicit_metric and re.search(r"\b(sales|sold|best|top|worst|performance)\b", q):
        qs.append({"id": "metric", "text": "How should I measure it?", "options": list(METRICS)})

    group = next(
        (g for g in GROUPS if re.search(rf"\b{g[:-1]}(?:y|ies)\b" if g.endswith("y") else rf"\b{g}s?\b", q)),
        None,
    ) or answers.get("rank_by")
    is_ranking = bool(re.search(r"\b(top|best|worst|bottom)\b", q))
    if is_ranking and not group:
        qs.append({"id": "rank_by", "text": "What should I rank?", "options": list(GROUPS)})

    rank_num_match = re.search(r"\b(?:top|best|worst|bottom)\s+(\d+)\b", q)
    if is_ranking and not rank_num_match and "top_n" not in answers:
        qs.append({"id": "top_n", "text": "How many results?", "options": ["3", "5", "10"]})

    last_n_days = re.search(r"\blast\s+(\d+)\s+days\b", q)
    has_time_phrase = bool(re.search(r"\b(recently?|lately|last month|this year)\b", q) or last_n_days)
    if has_time_phrase and "time" not in answers and re.search(r"\b(recently?|lately)\b", q):
        qs.append({"id": "time", "text": '"Recent" is vague. Which range?', "options": list(TIMES)})
    if has_time_phrase and "date_col" not in answers and not re.search(r"\b(ship|shipped|placed|ordered|order_date|ship_date)\b", q):
        qs.append({
            "id": "date_col",
            "text": "Which date should the range apply to?",
            "options": ["order_date", "ship_date"],
        })

    if qs:
        return {"status": "clarify", "questions": qs[:2]}

    assumptions: list[str] = []
    if "metric" in answers:
        metric_label = answers["metric"]
        metric_sql = METRICS[metric_label]
    elif re.search(r"\b(unit|units|quantity)\b", q):
        metric_sql = METRICS["Units sold"]
    elif re.search(r"\b(how many|count|number of)\b", q):
        metric_sql = METRICS["Number of orders"]
    elif "revenue" in q:
        metric_sql = METRICS["Revenue (price x quantity)"]
        assumptions.append("Calculated revenue as SUM(quantity * price)")
    else:
        metric_sql = METRICS["Revenue (price x quantity)"]
        assumptions.append("Defaulted metric to Revenue (SUM(quantity * price))")

    if "date_col" in answers:
        date_col = answers["date_col"]
    elif "ship" in q:
        date_col = "ship_date"
    else:
        date_col = "order_date"
        if has_time_phrase or "time" in answers:
            assumptions.append("Applied date filter on order_date")

    where: list[str] = []
    time_label = answers.get("time") or (
        "Last month" if "last month" in q else "This year" if "this year" in q else None
    )
    if time_label:
        where.append(_build_time_clause(f"o.{date_col}", time_label, today))
    elif last_n_days:
        days = int(last_n_days.group(1))
        start = (date.fromisoformat(today) - timedelta(days=days)).isoformat()
        where.append(f"o.{date_col} >= '{start}'")

    if "completed" in q and "cancelled" not in q:
        where.append("o.status = 'completed'")
    elif "cancelled" in q:
        where.append("o.status = 'cancelled'")
    elif "pending" in q:
        where.append("o.status = 'pending'")
    else:
        assumptions.append("Included all order statuses (completed, pending, cancelled)")

    raw_n = answers.get("top_n") or (rank_num_match.group(1) if rank_num_match else None)
    limit_val: int | None = None
    if raw_n is not None:
        try:
            limit_val = int(raw_n)
        except (TypeError, ValueError) as exc:
            raise InvalidClarificationAnswer(f"top_n must be an integer, got {raw_n!r}") from exc
        if limit_val < 1 or limit_val > 200:
            raise InvalidClarificationAnswer("top_n must be between 1 and 200")

    select_parts = []
    if group:
        select_parts.append(f"{GROUPS[group]} AS {group}")
    select_parts.append(f"{metric_sql} AS value")

    sql = (
        f"SELECT {', '.join(select_parts)}\n"
        "FROM orders o\n"
        "JOIN customers c ON c.id = o.customer_id\n"
        "JOIN products p ON p.id = o.product_id"
    )
    if where:
        sql += "\nWHERE " + " AND ".join(where)
    if group:
        order_dir = "ASC" if re.search(r"\b(worst|bottom)\b", q) else "DESC"
        sql += f"\nGROUP BY 1\nORDER BY value {order_dir}"
    if limit_val is not None:
        sql += f"\nLIMIT {limit_val}"

    return {"status": "ready", "sql": sql, "assumptions": assumptions}
