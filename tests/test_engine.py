import json
import pytest
from fastapi.testclient import TestClient

from app import engine
from app.db import UnsafeSQL, get_schema_info, make_db, run_select
from app.main import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ASKSQL_MODEL", raising=False)
    monkeypatch.delenv("ASKSQL_BASE_URL", raising=False)


@pytest.mark.parametrize(
    "bad",
    [
        "DROP TABLE orders",
        "SELECT 1; DELETE FROM orders",
        "UPDATE orders SET quantity=0",
        "INSERT INTO customers VALUES (99, 'X', 'North')",
        "PRAGMA table_info(orders)",
        "ATTACH DATABASE ':memory:' AS extra",
    ],
)
def test_guard_blocks_writes(bad):
    with pytest.raises(UnsafeSQL):
        run_select(make_db(), bad)


def test_guard_allows_select_cte_literals_and_comments():
    db = make_db()
    cols, rows = run_select(db, "SELECT COUNT(*) AS n FROM orders -- total orders")
    assert cols == ["n"] and rows[0][0] == 400

    cols2, rows2 = run_select(
        db,
        "WITH c AS (SELECT region FROM customers WHERE name != 'delete;drop') SELECT COUNT(*) AS n FROM c",
    )
    assert cols2 == ["n"] and rows2[0][0] == 12


def test_schema_introspection():
    info = get_schema_info(make_db())
    names = [t["name"] for t in info["tables"]]
    assert names == ["customers", "orders", "products"]
    orders_tbl = next(t for t in info["tables"] if t["name"] == "orders")
    assert orders_tbl["row_count"] == 400


def test_clear_question_runs_without_asking():
    r = client.post("/ask", json={"question": "Show revenue by region"}).json()
    assert r["status"] == "ready"
    assert len(r["rows"]) == 4
    assert r["assumptions"]


def test_ambiguous_question_triggers_clarification_then_runs():
    r = client.post("/ask", json={"question": "Top products"}).json()
    assert r["status"] == "clarify"
    ids = {q["id"] for q in r["questions"]}
    assert "metric" in ids and "top_n" in ids
    r2 = client.post(
        "/clarify",
        json={"session_id": r["session_id"], "answers": {"metric": "Units sold", "top_n": "3"}},
    ).json()
    assert r2["status"] == "ready"
    assert len(r2["rows"]) == 3


def test_vague_time_and_date_column_are_asked():
    r = client.post("/ask", json={"question": "revenue recently"}).json()
    assert {q["id"] for q in r["questions"]} == {"time", "date_col"}


def test_last_30_days_does_not_satisfy_top_n():
    r = client.post("/ask", json={"question": "Top products in the last 30 days"}).json()
    assert r["status"] == "clarify"
    ids = {q["id"] for q in r["questions"]}
    assert "top_n" in ids and "metric" in ids


def test_invalid_clarification_answer_returns_400():
    r = client.post("/ask", json={"question": "Top products"}).json()
    bad = client.post(
        "/clarify",
        json={"session_id": r["session_id"], "answers": {"metric": "Units sold", "top_n": "five"}},
    )
    assert bad.status_code == 400


def test_api_routes_health_schema_ui_and_errors():
    assert client.get("/").status_code == 200
    health = client.get("/api/health").json()
    assert health["status"] == "ok" and health["provider"] == "heuristic"

    schema_resp = client.get("/api/schema").json()
    assert len(schema_resp["tables"]) == 3
    assert len(schema_resp["examples"]) >= 4

    assert client.post("/ask", json={"question": "   "}).status_code == 422
    assert client.post("/clarify", json={"session_id": "missing", "answers": {}}).status_code == 404


def test_groq_gpt_oss_120b_config_and_llm_flow(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    cfg = engine.get_llm_config()
    assert cfg["provider"] == "groq"
    assert cfg["model"] == "openai/gpt-oss-120b"
    assert cfg["base_url"] == "https://api.groq.com/openai/v1"

    def fake_invoke(cfg_arg, system_prompt, user_prompt):
        return '```json\n{"status":"ready","sql":"SELECT region, COUNT(*) AS n FROM customers GROUP BY 1","assumptions":["Included all customers"]}\n```'

    monkeypatch.setattr(engine, "_invoke_llm", fake_invoke)
    r = client.post("/ask", json={"question": "Customers per region"}).json()
    assert r["status"] == "ready"
    assert r["mode"] == "llm"
    assert r["model"] == "openai/gpt-oss-120b"
    assert len(r["rows"]) == 4

    # Follow-up in same session increments history_turns
    r_follow = client.post(
        "/ask",
        json={"question": "Only North region", "session_id": r["session_id"]},
    ).json()
    assert r_follow["history_turns"] == 2


def test_llm_sql_self_repair_loop(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    calls = {"count": 0}

    def fake_invoke(cfg_arg, system_prompt, user_prompt):
        calls["count"] += 1
        if calls["count"] == 1:
            return json.dumps({
                "status": "ready",
                "sql": "SELECT nonexistent_col FROM customers",
                "assumptions": [],
            })
        return json.dumps({
            "sql": "SELECT COUNT(*) AS n FROM customers",
            "assumptions": ["Repaired column reference"],
        })

    monkeypatch.setattr(engine, "_invoke_llm", fake_invoke)
    r = client.post("/ask", json={"question": "How many customers?"}).json()
    assert r["status"] == "ready"
    assert r["repaired"] is True
    assert r["rows"] == [[12]]


def test_llm_malformed_json_degrades_to_heuristic(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setattr(engine, "_invoke_llm", lambda *a, **kw: "not json at all")
    r = client.post("/ask", json={"question": "Show revenue by region"}).json()
    assert r["status"] == "ready"
    assert r["mode"] == "heuristic_fallback"
    assert "fallback_reason" in r
