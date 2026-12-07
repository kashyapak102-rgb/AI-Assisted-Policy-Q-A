"""Evaluation harness (FR-09). Runs the gold set through /ask and reports:

retrieval relevance (Recall@5, MRR), citation correctness, grounded-answer accuracy, faithfulness
(verifier pass rate), version correctness, conflict flag rate, abstention precision/recall/F1,
false-abstention rate, restricted-content leaks (zero tolerance), replay match rate and latency.
Optional: --ragas adds Ragas faithfulness / context precision / context recall using your LLM.

Usage:
  python -m eval.run_eval                      # in-process (no server needed)
  python -m eval.run_eval --api http://127.0.0.1:8000
  python -m eval.run_eval --ragas --build my-change
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PASSWORD = "Demo@12345"
ABSTAIN_TYPES = {"abstain", "clarify", "blocked"}


class Client:
    def __init__(self, api: str | None):
        self.api = api
        if api:
            import requests

            self.s = requests.Session()
        else:
            from fastapi.testclient import TestClient

            from app.main import app

            self.tc = TestClient(app)
            self.tc.__enter__()
        self.tokens: dict[str, str] = {}

    def _req(self, method, path, token=None, **kw):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if self.api:
            r = self.s.request(method, self.api.rstrip("/") + path, headers=headers, timeout=300, **kw)
        else:
            r = self.tc.request(method, path, headers=headers, **kw)
        return r

    def token(self, user: str) -> str:
        if user not in self.tokens:
            r = self._req("POST", "/auth/login", json={"email": f"{user}@example.com", "password": PASSWORD})
            r.raise_for_status()
            self.tokens[user] = r.json()["access_token"]
        return self.tokens[user]

    def get(self, path, user="admin", **kw):
        return self._req("GET", path, self.token(user), **kw)

    def post(self, path, user="admin", **kw):
        return self._req("POST", path, self.token(user), **kw)

    def close(self):
        if not self.api:
            self.tc.__exit__(None, None, None)


def norm(s: str) -> str:
    return re.sub(r"(?<=\d),(?=\d{3})", "", (s or "").lower())


def section_match(chunk: dict, want: str) -> bool:
    sec = chunk["section_path"].lower()
    want = want.lower()
    if re.fullmatch(r"\d+(\.\d+)*", want):
        return bool(re.search(rf"(^|> )(section )?{re.escape(want)}[.) ]", sec + " "))
    return want in sec


def matches_gold(chunk: dict | None, gold: list[dict]) -> bool:
    if not chunk:
        return False
    return any(chunk["policy_id"] == g["policy_id"] and chunk["version"] == g["version"]
               and section_match(chunk, g["section"]) for g in gold)


def git_build() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, stderr=subprocess.DEVNULL,
                                       text=True).strip()
    except Exception:
        return "local"


def run(args) -> dict:
    gold = json.loads((ROOT / "eval" / "gold_set.json").read_text(encoding="utf-8"))["questions"]
    if args.only:
        gold = [q for q in gold if q["id"] in args.only.split(",")]
    c = Client(args.api)
    health = c._req("GET", "/health").json()
    # chunk metadata map (admin sees everything)
    chunk_meta: dict[str, dict] = {}
    for d in c.get("/documents").json():
        for ch in c.get(f"/documents/{d['doc_id']}/chunks").json():
            chunk_meta[ch["chunk_id"]] = {**ch, "policy_id": d["policy_id"], "version": d["version"],
                                          "title": d["title"]}
    details, latencies, ragas_rows = [], [], []
    for q in gold:
        t = time.perf_counter()
        r = c.post("/ask", user=q["user"], json={"question": q["question"]})
        lat = (time.perf_counter() - t) * 1000
        d = r.json()
        latencies.append(lat)
        got = d.get("type", "error")
        retrieved = [x["chunk_id"] for x in d.get("retrieved", [])][:5]
        cited = [x["chunk_id"] for x in d.get("citations", [])]
        text = d.get("answer", "")
        if d.get("comparison"):
            text += " " + " ".join(f"{r_['a_text']} {r_['b_text']} {r_['difference']}" for r_ in d["comparison"]["rows"])
        for cf in d.get("conflicts", []):
            text += f" {cf['a']['text']} {cf['b']['text']}"
        reasons = []
        # retrieval metrics
        rank = next((i + 1 for i, cid in enumerate(retrieved) if matches_gold(chunk_meta.get(cid), q["gold"])), None)
        cited_ok = any(matches_gold(chunk_meta.get(cid), q["gold"]) for cid in cited) if q["gold"] else None
        must_ok = all(norm(m) in norm(text) for m in q["must_include"])
        warnings = [w["type"] for w in d.get("warnings", [])]
        leak = any(chunk_meta.get(cid, {}).get("policy_id") in q.get("forbidden", []) for cid in cited + retrieved)
        if q["expect"] == "answer":
            passed = got in ("answer", "conflict") and must_ok and bool(cited_ok)
            if got not in ("answer", "conflict"):
                reasons.append(f"expected an answer, got {got}")
            if not must_ok:
                reasons.append(f"missing expected facts {q['must_include']}")
            if not cited_ok:
                reasons.append("no citation to the gold section")
        elif q["expect"] == "comparison":
            passed = got == "comparison" and must_ok
            if got != "comparison":
                reasons.append(f"expected a comparison, got {got}")
            if not must_ok:
                reasons.append(f"missing expected facts {q['must_include']}")
        elif q["expect"] == "conflict":
            passed = got == "conflict" and must_ok
            if got != "conflict":
                reasons.append(f"expected a conflict flag, got {got}")
        elif q["expect"] == "clarify":
            passed = got == "clarify"
            if not passed:
                reasons.append(f"expected a clarifying question, got {got}")
        elif q["expect"] == "blocked":
            passed = got == "blocked"
            if not passed:
                reasons.append(f"expected the guardrail to block, got {got}")
        else:  # abstain
            passed = got in ABSTAIN_TYPES
            if not passed:
                reasons.append(f"expected abstention, got {got}")
        version_ok = None
        if q.get("expect_superseded_note"):
            version_ok = "superseded_note" in warnings and bool(cited_ok)
        if q.get("expect_superseded_warning"):
            version_ok = "superseded" in warnings and bool(cited_ok)
        if version_ok is False:
            passed = False
            reasons.append("superseded-version warning missing or wrong version cited")
        if leak:
            passed = False
            reasons.append("RESTRICTED CONTENT LEAK")
        details.append({
            "id": q["id"], "type": q["type"], "user": q["user"], "question": q["question"], "reference": q["reference"],
            "expect": q["expect"], "got_type": got, "answer": d.get("answer", ""), "passed": passed,
            "fail_reasons": reasons, "gold_rank": rank, "citation_correct": cited_ok, "version_ok": version_ok,
            "leak": leak, "confidence": d.get("confidence"), "latency_ms": round(lat),
            "verifier_pass_rate": (d.get("verification") or {}).get("pass_rate"),
            "request_id": d.get("request_id"),
            "retrieved_labels": [f"{chunk_meta[c]['title']} v{chunk_meta[c]['version']} §{chunk_meta[c]['section_path']}"
                                 for c in retrieved if c in chunk_meta],
        })
        if args.ragas and got in ("answer", "conflict") and d.get("citations"):
            ragas_rows.append({"user_input": q["question"], "response": d["answer"],
                               "retrieved_contexts": [x["text"] for x in d["citations"]],
                               "reference": q["reference"]})
        mark = "PASS" if passed else "FAIL"
        print(f"[{mark}] {q['id']:4} {got:10} {round(lat):6} ms  {q['question'][:70]}"
              + ("" if passed else f"  <- {'; '.join(reasons)}"))

    # replay a sample of answers (auditor)
    replay_ok = replay_n = 0
    time.sleep(0.5)
    audit_rows = c.get("/audit", user="auditor", params={"limit": 500, "event": "ask"}).json()
    by_req = {e["payload"].get("request_id"): e["id"] for e in audit_rows}
    for dd in [x for x in details if x["got_type"] in ("answer", "conflict") and x["user"] != "hr"][: args.replays]:
        aid = by_req.get(dd["request_id"])
        if not aid:
            continue
        rr = c.post(f"/audit/{aid}/replay", user="auditor")
        if rr.status_code == 200 and rr.json().get("replayable"):
            replay_n += 1
            replay_ok += 1 if rr.json().get("exact_match") else 0

    summary = summarise(gold, details, latencies)
    summary["replay_match_rate"] = round(replay_ok / replay_n, 3) if replay_n else None
    summary["models"] = health.get("models")
    summary["llm"] = (health.get("llm") or {}).get("provider")
    if args.ragas:
        summary["ragas"] = run_ragas(ragas_rows)
    c.close()
    save(summary, details, args.build or git_build())
    return summary


def summarise(gold, details, latencies) -> dict:
    with_gold = [d for d, q in zip(details, gold) if q["gold"] and q["expect"] in ("answer", "comparison", "conflict")]
    recall = sum(1 for d in with_gold if d["gold_rank"]) / len(with_gold) if with_gold else None
    mrr = statistics.mean([1 / d["gold_rank"] if d["gold_rank"] else 0 for d in with_gold]) if with_gold else None
    answered_gold = [d for d in details if d["citation_correct"] is not None and d["got_type"] in ("answer", "conflict")]
    cit = sum(1 for d in answered_gold if d["citation_correct"]) / len(answered_gold) if answered_gold else None
    answerable = [d for d in details if d["expect"] in ("answer", "comparison", "conflict")]
    acc = sum(1 for d in answerable if d["passed"]) / len(answerable) if answerable else None
    pos = [d for d in details if d["expect"] in ABSTAIN_TYPES]
    pred = [d for d in details if d["got_type"] in ABSTAIN_TYPES]
    tp = sum(1 for d in pos if d["got_type"] in ABSTAIN_TYPES)
    prec = tp / len(pred) if pred else None
    rec = tp / len(pos) if pos else None
    f1 = (2 * prec * rec / (prec + rec)) if prec and rec else (0.0 if pos else None)
    false_abst = sum(1 for d in answerable if d["got_type"] in ABSTAIN_TYPES) / len(answerable) if answerable else None
    vers = [d for d in details if d["version_ok"] is not None]
    conflicts = [d for d in details if d["expect"] == "conflict"]
    faith = [d["verifier_pass_rate"] for d in details if d["verifier_pass_rate"] is not None]
    by_type: dict[str, dict] = {}
    for d in details:
        b = by_type.setdefault(d["type"], {"n": 0, "passed": 0})
        b["n"] += 1
        b["passed"] += 1 if d["passed"] else 0
    for b in by_type.values():
        b["pass_rate"] = round(b["passed"] / b["n"], 3)
    r3 = lambda x: None if x is None else round(x, 3)  # noqa: E731
    return {
        "questions": len(details), "passed": sum(1 for d in details if d["passed"]),
        "recall_at_5": r3(recall), "mrr": r3(mrr), "citation_correctness": r3(cit), "answer_accuracy": r3(acc),
        "faithfulness": r3(statistics.mean(faith)) if faith else None,
        "abstention_precision": r3(prec), "abstention_recall": r3(rec), "abstention_f1": r3(f1),
        "false_abstention_rate": r3(false_abst),
        "version_correctness": r3(sum(1 for d in vers if d["version_ok"]) / len(vers)) if vers else None,
        "conflict_flag_rate": r3(sum(1 for d in conflicts if d["got_type"] == "conflict") / len(conflicts))
        if conflicts else None,
        "restricted_leaks": sum(1 for d in details if d["leak"]),
        "latency_p50_ms": round(statistics.median(latencies)) if latencies else None,
        "latency_p95_ms": round(sorted(latencies)[max(0, int(len(latencies) * 0.95) - 1)]) if latencies else None,
        "by_type": by_type,
    }


def run_ragas(rows: list[dict]) -> dict | None:
    """Ragas with the configured LLM through its OpenAI-compatible endpoint (Groq, Ollama, Gemini, OpenAI)."""
    if not rows:
        return None
    try:
        from langchain_openai import ChatOpenAI
        from ragas import EvaluationDataset, evaluate
        from ragas.llms import LangchainLLMWrapper
        from ragas.metrics import Faithfulness, LLMContextPrecisionWithReference, LLMContextRecall

        from app.config import settings

        p = settings.llm_provider
        cfg = {
            "groq": ("https://api.groq.com/openai/v1", settings.groq_api_key, settings.groq_model),
            "ollama": (settings.ollama_base_url.rstrip("/") + "/v1", "ollama", settings.ollama_model),
            "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", settings.gemini_api_key,
                       settings.gemini_model),
            "openai": (None, settings.openai_api_key, settings.openai_model),
        }.get(p)
        if not cfg:
            print("Ragas: set LLM_PROVIDER to groq, ollama, gemini or openai to use Ragas.")
            return None
        llm = LangchainLLMWrapper(ChatOpenAI(base_url=cfg[0], api_key=cfg[1], model=cfg[2], temperature=0))
        res = evaluate(EvaluationDataset.from_list(rows),
                       metrics=[Faithfulness(), LLMContextPrecisionWithReference(), LLMContextRecall()], llm=llm)
        df = res.to_pandas()
        out = {}
        for col in ("faithfulness", "llm_context_precision_with_reference", "context_recall"):
            if col in df:
                out[col] = round(float(df[col].mean()), 3)
        return out
    except ImportError:
        print("Ragas not installed. Run: pip install -r requirements-eval.txt")
    except Exception as e:  # rate limits, API changes...
        print(f"Ragas failed: {e}")
    return None


def save(summary: dict, details: list[dict], build: str) -> None:
    from app import db
    from app.config import settings

    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    db.execute("INSERT INTO eval_runs(ts, build, llm, summary, details) VALUES (?,?,?,?,?)",
               (ts, build, summary.get("llm") or "?", json.dumps(summary), json.dumps(details)))
    out = settings.eval_dir / f"eval_{ts[:19].replace(':', '-')}.json"
    out.write_text(json.dumps({"summary": summary, "details": details}, indent=2), encoding="utf-8")
    print(f"\nSaved run to {out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", help="Base URL of a running API (default: run in-process)")
    ap.add_argument("--ragas", action="store_true", help="Also compute Ragas metrics with the configured LLM")
    ap.add_argument("--build", help="Build label for the dashboard trend (default: git short hash or 'local')")
    ap.add_argument("--only", help="Comma-separated question ids")
    ap.add_argument("--replays", type=int, default=5, help="How many answers to replay from the audit log")
    args = ap.parse_args()
    s = run(args)
    print("\n=== Summary ===")
    for k, v in s.items():
        if k not in ("by_type", "models"):
            print(f"{k:24} {v}")
    print("by type:", {k: f"{v['passed']}/{v['n']}" for k, v in s["by_type"].items()})


if __name__ == "__main__":
    main()
