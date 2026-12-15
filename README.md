# Ask-SQL: Clarification-First Text-to-SQL Workbench

Ask a database questions in plain English. Instead of silently guessing on ambiguous prompts, **Ask-SQL** detects missing parameters, asks targeted clarifications through an interactive UI, validates generated queries with a SQLite engine-level read-only authorizer, and runs an automatic SQL self-repair loop on execution errors.

```
Question ──► Clarification Engine (openai/gpt-oss-120b / Heuristic) ──► Ambiguous? ──Yes──► Interactive UI Clarifications
                 ▲                                                           │ No
                 └────────────────── Follow-up / Repair ─────────────────────▼
                                                                 SQLite Authorizer Guard (SELECT/CTE only)
                                                                             │
                                                                             ▼
                                                              Table, Chart & CSV/JSON Results + Assumptions
```

## Key Engineering Highlights
- **Clarification-First Contract (`app/engine.py`)**: Strict Pydantic-validated JSON contract (`clarify` | `ready`) powered by **`openai/gpt-oss-120b`** (via Groq's OpenAI-compatible API, with optional OpenAI/Anthropic support and deterministic offline heuristic fallback).
- **Engine-Level SQL Security (`app/db.py`)**: Uses SQLite's `set_authorizer` (`SQLITE_SELECT`, `SQLITE_READ`, `SQLITE_FUNCTION` allowlist) alongside quote-aware single-statement parsing and `PRAGMA query_only = ON` so LLM output cannot mutate data or run multi-statement injections.
- **Automatic SQL Self-Repair (`app/main.py`)**: If generated SQL raises a SQLite `OperationalError`, the backend feeds the error back to the LLM for a single repair attempt before failing.
- **Interactive Web Workbench (`app/static/`)**: Live schema explorer (`/api/schema`), 1-click ambiguous vs. clear demo prompts, clickable clarification pills + custom input, syntax-highlighted SQL viewer, explicit assumptions display, sortable table, auto bar-chart view, and CSV/JSON export.
- **Evaluation Harness (`evals/`)**: Benchmark dataset of clear vs. ambiguous queries measuring clarification precision/recall and SQL execution exact-match accuracy.

## Quick Start
```bash
pip install -r requirements.txt

# Configure Groq API key for openai/gpt-oss-120b (omit to run in offline heuristic mode)
cp .env.example .env

# Start the web UI + API server
uvicorn app.main:app --reload
```
Open **http://localhost:8000** for the interactive workbench, or **http://localhost:8000/docs** for OpenAPI/Swagger docs.

## Testing & Evaluation
```bash
# Run unit & API test suite
pytest

# Run clarification + execution accuracy benchmark
python evals/run_eval.py
```

## API Overview
- `GET /` — Interactive Text-to-SQL Workbench UI
- `GET /api/health` — Active provider, model, and session count
- `GET /api/schema` — Dynamic SQLite table/column introspection and sample values
- `POST /ask` — Start a question or submit a follow-up (`{"question": "...", "session_id": "..."}`)
- `POST /clarify` — Submit clarification answers (`{"session_id": "...", "answers": {...}}`)
