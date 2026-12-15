"""Evaluation harness measuring clarification precision/recall and SQL execution accuracy."""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import make_db, run_select  # noqa: E402
from app.engine import analyze, get_llm_config  # noqa: E402


def _normalize_rows(rows: list[tuple], ordered: bool = False) -> list[tuple]:
    out = [
        tuple(round(v, 4) if isinstance(v, float) else v for v in row)
        for row in rows
    ]
    return out if ordered else sorted(out, key=lambda r: tuple(str(x) for x in r))


def run_eval() -> int:
    parser = argparse.ArgumentParser(description="Run Ask-SQL evaluation benchmark")
    parser.add_argument("--offline", action="store_true", help="Force offline heuristic mode without loading .env keys")
    args = parser.parse_args()

    if args.offline:
        for key in ("GROQ_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            os.environ.pop(key, None)
    else:
        load_dotenv(ROOT / ".env")
    dataset = json.loads((Path(__file__).resolve().parent / "dataset.json").read_text(encoding="utf-8"))
    db = make_db()
    today_iso = date.today().isoformat()
    cfg = get_llm_config()

    tp = fp = fn = tn = 0
    exec_ok = 0
    exact_match = 0

    print(f"Running Ask-SQL eval ({len(dataset)} cases) | provider={cfg['provider']} model={cfg['model']}\n")
    for case in dataset:
        first = analyze(case["question"], {}, today_iso)
        got_clarify = first["status"] == "clarify"
        want_clarify = case["expected_status"] == "clarify"

        if want_clarify and got_clarify:
            tp += 1
        elif not want_clarify and got_clarify:
            fp += 1
        elif want_clarify and not got_clarify:
            fn += 1
        else:
            tn += 1

        final = first
        if final["status"] == "clarify" and case.get("answers"):
            final = analyze(case["question"], case["answers"], today_iso)

        sql_ok = False
        matched = False
        if final["status"] == "ready":
            try:
                _, got_rows = run_select(db, final["sql"])
                sql_ok = True
                exec_ok += 1
                _, ref_rows = run_select(db, case["reference_sql"])
                is_ordered = "limit " in case["reference_sql"].lower()
                if _normalize_rows(got_rows, ordered=is_ordered) == _normalize_rows(ref_rows, ordered=is_ordered):
                    matched = True
                    exact_match += 1
            except Exception as exc:
                print(f"[FAIL] {case['id']}: SQL error: {exc}")

        status_flag = "PASS" if (got_clarify == want_clarify and sql_ok and matched) else "WARN"
        print(
            f"[{status_flag}] {case['id']:<30} "
            f"clarify={got_clarify} (expected={want_clarify}) | sql_ok={sql_ok} | exact_match={matched}"
        )

    precision = tp / (tp + fp) if (tp + fp) else 1.0
    recall = tp / (tp + fn) if (tp + fn) else 1.0
    print("\n--- Summary ---")
    print(f"Clarification Precision: {precision:.1%} ({tp}/{tp + fp})")
    print(f"Clarification Recall:    {recall:.1%} ({tp}/{tp + fn})")
    print(f"SQL Execution Valid:     {exec_ok}/{len(dataset)} ({exec_ok / len(dataset):.1%})")
    print(f"Execution Exact Match:   {exact_match}/{len(dataset)} ({exact_match / len(dataset):.1%})")
    return 0


if __name__ == "__main__":
    raise SystemExit(run_eval())
