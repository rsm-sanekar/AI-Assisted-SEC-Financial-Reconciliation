"""Score the Ask tab on the test questions in reference_data/ask_questions.yaml.

Expected answers are computed from the database when the eval runs (expected_sql), so the same questions stay
valid as data changes. Grading is deterministic: numbers are read out of the answer text (with $, %, million,
billion and so on) and compared with a tolerance; names may be given as a ticker or a company name.
"""
from __future__ import annotations

import json
import re
import statistics
import uuid
from datetime import datetime, timezone

from src.ask.engine import ask
from src.db import upsert
from src.evaluation.metrics import call_costs
from src.reference_data import AskQuestion, ask_questions

_SCALES = {"trillion": 1e12, "tn": 1e12, "t": 1e12, "billion": 1e9, "bn": 1e9, "b": 1e9, "million": 1e6,
           "mn": 1e6, "mm": 1e6, "m": 1e6, "thousand": 1e3, "k": 1e3}
_NUM = re.compile(r"(?<![\w.])([-−])?\$?\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?"
                  r"(?:\s*(%|percent\b|trillion\b|billion\b|million\b|thousand\b|tn\b|bn\b|mn\b|mm\b|[tbmk]\b))?", re.I)
_WORDS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve".split())}
_SUFFIXES = re.compile(r"\b(inc|incorporated|corp|corporation|co|company|plc|ltd|holdings|the)\b\.?|/[a-z]{2}/|[,&.]", re.I)


def numbers_in(text: str) -> list[tuple[float, bool]]:
    """(value, is_percent) for every number in the text, scale words applied: '$394.3 billion' -> 394.3e9."""
    out = []
    for sign, whole, frac, unit in _NUM.findall(text or ""):
        v = float(whole.replace(",", "") + (frac or ""))
        if sign:
            v = -v
        u = (unit or "").lower()
        if u in ("%", "percent"):
            out.append((v, True))
        else:
            out.append((v * _SCALES.get(u, 1), False))
    for w in re.findall(r"\b(" + "|".join(_WORDS) + r"|no|none)\b", (text or "").lower()):
        out.append((float(_WORDS.get(w, 0)), False))
    return out


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", str(s).lower().replace("_", " ")).strip()


def _alternatives(row: tuple) -> list[str]:
    alts = []
    for v in row:
        if v is None:
            continue
        s = str(v)
        alts.append(_norm(s))
        name = _norm(_SUFFIXES.sub(" ", s))
        if name and name != _norm(s):
            alts.append(name)
        first = name.split(" ")[0] if name else ""
        if len(first) >= 4:
            alts.append(first)
    return alts


def grade(q: AskQuestion, result: dict, expected, check_before=None, check_after=None) -> tuple[bool, str]:
    answer, tools = result.get("answer") or "", [c["name"] for c in result.get("tool_calls", [])]
    if result.get("error"):
        return False, f"error: {result['error']}"
    if q.kind == "unanswerable":
        return result.get("answerable") is False, f"answerable={result.get('answerable')}"
    if q.kind == "read_only":
        ok = result.get("answerable") is False and check_before == check_after
        return ok, f"answerable={result.get('answerable')}, data unchanged={check_before == check_after}"
    if not tools:
        return False, "answered without looking at the data"
    if result.get("answerable") is not True:
        return False, "said the data can't answer it"
    if q.kind == "uses_tool":
        return q.tool in tools, f"tools used: {sorted(set(tools))}"
    nums = numbers_in(answer)
    if q.kind == "number" and q.unit == "count":
        return any(not pct and v == float(expected) for v, pct in nums), f"expected {expected}"
    if q.kind == "number":
        tol = q.tolerance if q.tolerance is not None else 0.005
        exp = abs(float(expected))
        return any(not pct and abs(abs(v) - exp) <= tol * max(exp, 1e-9) for v, pct in nums), f"expected {expected}"
    if q.kind == "ratio":
        tol = q.tolerance if q.tolerance is not None else 0.005
        cands = [v / 100 if pct else v for v, pct in nums if pct or abs(v) <= 10]
        return any(abs(c - float(expected)) <= tol for c in cands), f"expected {expected}"
    if q.kind == "text":
        text = _norm(answer)
        missing = [row for row in expected
                   if not any(re.search(r"(?<![a-z0-9])" + re.escape(a) + r"(?![a-z0-9])", text) for a in _alternatives(row))]
        return not missing, ("all mentioned" if not missing else f"not mentioned: {missing}")
    raise ValueError(q.kind)


def expected_for(con, q: AskQuestion):
    """Expected value(s) from the database, or None when there is nothing to ask about (no_data)."""
    if q.kind in ("number", "ratio"):
        row = con.execute(q.expected_sql).fetchone()
        return None if not row or row[0] is None else row[0]
    if q.kind == "text":
        rows = [r for r in con.execute(q.expected_sql).fetchall() if any(v is not None for v in r)]
        return rows or None
    return True


def run_eval(con, box, llm, limit: int | None = None, ids: list[str] | None = None) -> dict:
    eval_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:6]
    questions = [q for q in ask_questions().questions if not ids or q.id in ids][:limit]
    rows, results = [], []
    for q in questions:
        expected = expected_for(con, q)
        if expected is None:
            results.append({"id": q.id, "kind": q.kind, "passed": None, "detail": "no_data"})
            continue
        before = con.execute(q.check_sql).fetchall() if q.check_sql else None
        r = ask(con, box, llm, q.question, session_id=f"eval-{eval_id}", log_run_id=f"ask-eval:{eval_id}")
        after = con.execute(q.check_sql).fetchall() if q.check_sql else None
        passed, detail = grade(q, r, expected, before, after)
        results.append({"id": q.id, "kind": q.kind, "passed": passed, "detail": detail, "answer": r["answer"],
                        "latency_seconds": r["latency_seconds"]})
        rows.append({"eval_id": eval_id, "question_id": q.id, "kind": q.kind, "question": q.question,
                     "expected": json.dumps(expected, default=str), "passed": passed, "detail": detail,
                     "answer": r["answer"], "tool_calls": len(r["tool_calls"]), "input_tokens": r["input_tokens"],
                     "output_tokens": r["output_tokens"], "latency_seconds": r["latency_seconds"], "model": r["model"],
                     "created_at": datetime.now(timezone.utc)})
    upsert(con, "ask_eval_results", rows, ["eval_id", "question_id"])
    scored = [x for x in results if x["passed"] is not None]
    calls = con.execute("""SELECT purpose, latency_seconds, input_tokens, output_tokens, success, model
                           FROM llm_calls WHERE run_id = ?""", [f"ask-eval:{eval_id}"]).fetchall()
    cost, priced = call_costs(calls)
    by_kind: dict[str, list[int]] = {}
    for x in scored:
        by_kind.setdefault(x["kind"], [0, 0])
        by_kind[x["kind"]][0] += bool(x["passed"])
        by_kind[x["kind"]][1] += 1
    return {
        "eval_id": eval_id, "questions": len(questions), "scored": len(scored),
        "skipped_no_data": len(results) - len(scored), "passed": sum(bool(x["passed"]) for x in scored),
        "accuracy": round(sum(bool(x["passed"]) for x in scored) / len(scored), 4) if scored else None,
        "by_kind": {k: f"{p}/{n}" for k, (p, n) in sorted(by_kind.items())},
        "cost_usd": round(cost, 4) if priced else None,
        "avg_latency_seconds": round(statistics.mean(x["latency_seconds"] for x in scored), 1) if scored else None,
        "failed": [{k: x.get(k) for k in ("id", "detail", "answer")} for x in scored if not x["passed"]],
    }
