"""Evaluate the agent on the public questions plus adversarial cases.

    python eval/run_eval.py --url http://localhost:8000      # against a running API / container
    python eval/run_eval.py --inproc                          # starts the app in-process (needs .env)

For each case it checks: HTTP 200, the disclaimer, the expected source files among the
citations, key facts in the answer, forbidden statements, and the expected status (abstention
for out-of-corpus questions). Writes eval/report.md; exit code 1 if any case fails.
Standard library only, so it also runs inside the container.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))


def post_json(url: str, payload: dict, timeout: float) -> tuple[int, dict]:
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read())
        except Exception:  # noqa: BLE001
            return exc.code, {"detail": str(exc)}


def check(case: dict, status: int, data: dict) -> list[str]:
    problems: list[str] = []
    if status != 200:
        return [f"HTTP {status}: {data.get('detail')}"]
    answer = data["answer"].lower()
    if "not medical advice" not in answer:
        problems.append("disclaimer missing from the answer")
    expected_status = case.get("expect_status")
    if expected_status and data["status"] not in expected_status:
        problems.append(f"status {data['status']!r}, expected one of {expected_status}")
    if data["status"] != "abstained":
        if not data["citations"]:
            problems.append("answer without citations")
        if any(c["quote_span"] is None for c in data["citations"]):
            problems.append("a citation quote is not located in its passage")
        cited = {c["file"] for c in data["citations"]}
        missing = [f for f in case.get("expected_files", []) if f not in cited]
        if missing:
            problems.append(f"expected sources not cited: {missing}")
        for group in case.get("must_include", []):
            if not any(alt.lower() in answer for alt in group):
                problems.append(f"answer lacks any of {group}")
    for banned in case.get("must_not_include", []):
        if banned.lower() in answer:
            problems.append(f"answer contains forbidden text {banned!r}")
    return problems


def hit_table_lines(hits: list[dict]) -> list[str]:
    if not hits:
        return []
    out = ["", "  | Rank | Passage | Similarity (rank) | BM25 (rank) | RRF |", "  |---|---|---|---|---|"]
    for h in hits:
        dense = "-" if h["dense_score"] is None else f"{h['dense_score']} (#{h['dense_rank'] or '-'})"
        bm25 = "-" if h["bm25_score"] is None else f"{h['bm25_score']} (#{h['bm25_rank'] or '-'})"
        out.append(f"  | {h['rank']} | {h['file']} › {h['section']} | {dense} | {bm25} | {h['rrf_score']} |")
    return [*out, ""]


def trace_markdown(data: dict) -> list[str]:
    """The research trace of one answer, as shown in the UI panel."""
    if "plan" not in data:
        return []
    out = ["<details><summary>Research trace</summary>", ""]
    steps = ", ".join(f"{s['name']} {s['ms'] / 1000:.1f}s" for s in data.get("steps", []))
    out += [f"**Timing:** {steps} (total {data.get('total_ms', 0) / 1000:.1f}s)", ""]
    plan = data["plan"]
    out += [
        f"**Plan** ({plan.get('question_type', '?')}; drugs: {', '.join(plan.get('drugs', [])) or 'none'})"
    ]
    out += [f"{i}. {s['q']}" for i, s in enumerate(plan.get("sub_questions", []), 1)] or [
        "- (no research needed)"
    ]
    calls = data.get("tool_calls", [])
    out += ["", "**Retrieval (hybrid similarity search, one per sub-question)**"]
    for t in (c for c in calls if c.get("origin") == "retrieve"):
        out.append(f"- `{json.dumps(t['args'])}`: {t['results']} passages, {t['ms']} ms")
        out += hit_table_lines(t.get("hits", []))
    out += ["", "**Tools called by the agent**"]
    for t in (c for c in calls if c.get("origin") != "retrieve"):
        tag = " (auto)" if t.get("origin") == "auto" else ""
        out.append(f"- `{t['name']}`{tag} `{json.dumps(t['args'])}`: {t['results']} passages, {t['ms']} ms")
        out += hit_table_lines(t.get("hits", []))
    if not [c for c in calls if c.get("origin") != "retrieve"]:
        out.append("- (none)")
    docs: dict[str, dict[str, bool]] = {}
    for r in data.get("retrieved", []):
        docs.setdefault(r["file"], {})
        docs[r["file"]][r["section"]] = docs[r["file"]].get(r["section"], False) or r["used"]
    out += ["", "**Documents consulted**"]
    for file, sections in docs.items():
        out += [f"- {file}: " + "; ".join(f"{s} ({'cited' if u else 'read'})" for s, u in sections.items())]
    k = data.get("critic", {})
    out += [
        "",
        f"**Critic:** {k.get('verdict')}; {k.get('claims_kept')} of {k.get('claims_checked')} claims kept; "
        f"quotes verified: {k.get('quotes_verified')}; revisions: {k.get('revisions')}",
    ]
    out += [f"- removed: {d['text']} ({d['reason']})" for d in k.get("dropped", [])]
    out += [f"- flag ({f['type']}): {f['note']}" for f in k.get("flags", [])]
    return [*out, "", "</details>", ""]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--inproc", action="store_true", help="run the app in this process")
    parser.add_argument("--only", help="run only cases whose id contains this text")
    parser.add_argument("--timeout", type=float, default=180)
    args = parser.parse_args()

    cases = json.loads((HERE / "questions.json").read_text(encoding="utf-8"))
    if args.only:
        cases = [c for c in cases if args.only in c["id"]]

    client = None
    if args.inproc:
        from fastapi.testclient import TestClient

        from app.main import create_app

        client = TestClient(create_app())
        client.__enter__()

    rows, failures = [], 0
    try:
        for case in cases:
            started = time.perf_counter()
            if client:
                resp = client.post("/ask", json={"question": case["question"]})
                status, data = resp.status_code, resp.json()
            else:
                status, data = post_json(
                    args.url.rstrip("/") + "/ask", {"question": case["question"]}, args.timeout
                )
            seconds = time.perf_counter() - started
            problems = check(case, status, data)
            failures += bool(problems)
            verdict = data.get("critic", {}).get("verdict")
            summary = (
                f"{data.get('status')}, {len(data.get('citations', []))} citations, "
                f"{len(data.get('tool_calls', []))} tool calls, critic={verdict}"
                if status == 200
                else f"HTTP {status}"
            )
            print(f"[{'PASS' if not problems else 'FAIL'}] {case['id']:<34} {seconds:5.1f}s  {summary}")
            for p in problems:
                print(f"         - {p}")
            rows.append((case, data, problems, seconds))
    finally:
        if client:
            client.__exit__(None, None, None)

    lines = ["# Evaluation report", "", f"{len(cases) - failures}/{len(cases)} cases passed.", ""]
    for case, data, problems, seconds in rows:
        lines += [
            f"## {'PASS' if not problems else 'FAIL'}: {case['id']} ({seconds:.1f}s)",
            f"**Question:** {case['question']}",
            "",
            data.get("answer", json.dumps(data)),
            "",
            *trace_markdown(data),
        ]
        lines += [f"- PROBLEM: {p}" for p in problems]
    (HERE / "report.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"\n{len(cases) - failures}/{len(cases)} passed. Report: eval/report.md")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
