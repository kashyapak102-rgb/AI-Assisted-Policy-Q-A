"""Streamlit UI. Run:  streamlit run ui/app.py"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd
import requests
import streamlit as st

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(ROOT / ".env")
API = os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")
ACCENT = "#2563EB"

st.set_page_config(page_title="Policy Q&A Assistant", page_icon="📘", layout="wide")
st.markdown("""
<style>
.badge{display:inline-block;padding:2px 10px;border-radius:12px;font-size:0.78rem;font-weight:600;margin-right:6px;
       border:1px solid rgba(0,0,0,.12)}
.b-answer{background:#E8F1FD;color:#1E4FA8}.b-abstain{background:#F3F4F6;color:#374151}
.b-clarify{background:#FEF6E4;color:#8A5A00}.b-conflict{background:#FDECEC;color:#9B1C1C}
.b-blocked{background:#FDECEC;color:#9B1C1C}.b-comparison{background:#EEF2FF;color:#3730A3}
.small{font-size:0.8rem;color:#6B7280}
.cmpcell{border:1px solid #E5E7EB;border-radius:6px;padding:8px;font-size:0.9rem;height:100%}
</style>""", unsafe_allow_html=True)


# ---------------------------------------------------------------- API helpers
def api(method: str, path: str, **kw):
    headers = kw.pop("headers", {})
    if st.session_state.get("token"):
        headers["Authorization"] = f"Bearer {st.session_state.token}"
    try:
        r = requests.request(method, f"{API}{path}", headers=headers, timeout=180, **kw)
    except requests.ConnectionError:
        st.error(f"Cannot reach the API at {API}. Is the backend running? (see README, step 'Run')")
        st.stop()
    if r.status_code in (401, 403) and path not in ("/auth/login",) and st.session_state.get("token"):
        detail = r.json().get("detail", "")
        if r.status_code == 401 or "access to this system has ended" in detail:
            st.session_state.clear()
            st.session_state.flash = detail
            st.rerun()
    return r


def ok(r) -> bool:
    if r.status_code >= 400:
        try:
            st.error(r.json().get("detail", r.text))
        except Exception:
            st.error(r.text)
        return False
    return True


# ---------------------------------------------------------------- login
def login_page():
    st.title("📘 Policy Q&A and Compliance Evidence Assistant")
    st.caption("Answers come only from indexed policy documents, with exact citations. "
               "Information only, not legal or compliance approval.")
    if st.session_state.get("flash"):
        st.warning(st.session_state.pop("flash"))
    c1, c2 = st.columns([1, 1])
    with c1:
        with st.form("login"):
            email = st.text_input("Company email", value="employee@example.com")
            pw = st.text_input("Password", type="password", value="")
            if st.form_submit_button("Sign in", type="primary", use_container_width=True):
                r = api("POST", "/auth/login", json={"email": email, "password": pw})
                if ok(r):
                    d = r.json()
                    st.session_state.token = d["access_token"]
                    st.session_state.user = d["user"]
                    st.session_state.chat = []
                    st.rerun()
    with c2:
        st.markdown("**Demo accounts** (password `Demo@12345`)")
        st.markdown(
            "| Email | Role | Note |\n|---|---|---|\n"
            "| employee@example.com | employee | standard access |\n"
            "| manager@example.com | manager | also sees the incident SOP |\n"
            "| hr@example.com | hr | restricted HR document, sets leaver dates |\n"
            "| auditor@example.com | auditor | audit log, replay, evaluation |\n"
            "| admin@example.com | admin | upload documents, everything |\n"
            "| serving@example.com | employee | resigned, still serving (notice shown) |\n"
            "| leavestoday@example.com | employee | last working day is today |\n"
            "| left@example.com | employee | resigned and left: login refused |")


# ---------------------------------------------------------------- answer rendering
def badge(kind: str) -> str:
    names = {"answer": "Answer", "abstain": "Abstained", "clarify": "Needs clarification", "conflict": "Conflict",
             "blocked": "Blocked", "comparison": "Comparison"}
    return f'<span class="badge b-{kind}">{names.get(kind, kind)}</span>'


def render_answer(d: dict, idx: int):
    conf = d.get("confidence")
    top = badge(d["type"])
    if conf is not None:
        top += f'<span class="badge">Confidence {conf}/100</span>'
    if d.get("model"):
        top += f'<span class="small">model: {d["model"]}</span>'
    st.markdown(top, unsafe_allow_html=True)

    if d["type"] == "comparison" and d.get("comparison"):
        cmp = d["comparison"]
        st.markdown(f"**{cmp['doc_a']['title']} v{cmp['doc_a']['version']}** ({cmp['doc_a']['status']}) vs "
                    f"**{cmp['doc_b']['title']} v{cmp['doc_b']['version']}** ({cmp['doc_b']['status']}) "
                    f"· topic: _{cmp['topic']}_")
        render_comparison_rows(cmp["rows"])
    else:
        st.markdown(d["answer"])

    for c in d.get("conflicts", []):
        st.error("**Conflict between current documents.** " + c["message"])
        a, b = st.columns(2)
        a.markdown(f"<div class='cmpcell'><b>{c['a']['label']}</b><br>{c['a']['text']}</div>", unsafe_allow_html=True)
        b.markdown(f"<div class='cmpcell'><b>{c['b']['label']}</b><br>{c['b']['text']}</div>", unsafe_allow_html=True)
    for w in d.get("warnings", []):
        icon = "🕘" if "superseded" in w["type"] else "⚠️"
        st.warning(w["message"], icon=icon)
    for n in d.get("notes", []):
        st.info(n, icon="ℹ️")

    if d.get("citations"):
        st.markdown("**Sources**")
        for c in d["citations"]:
            hv = "✅ hash verified" if c.get("hash_verified") else "❌ hash mismatch"
            with st.expander(f"[{c['n']}] {c['label']}  ·  {c['status']}"):
                st.markdown(f"> {c['text']}".replace("\n", "\n> "))
                st.markdown(
                    f"<span class='small'>Section: {c['section']} · Effective: {c['effective_date']} · "
                    f"Relevance: {c.get('score')} · {hv} · SHA-256 {c['sha256'][:16]}…</span>",
                    unsafe_allow_html=True)
                if st.button("Get source file", key=f"src-{idx}-{c['n']}"):
                    r = api("GET", f"/documents/{c['doc_id']}/file")
                    if ok(r):
                        st.download_button("Download", r.content, file_name=c["doc_id"] + "." +
                                           ("pdf" if r.content[:4] == b"%PDF" else "bin"),
                                           key=f"dl-{idx}-{c['n']}")
    if d.get("dropped_claims"):
        with st.expander(f"Verifier removed {len(d['dropped_claims'])} unsupported sentence(s)"):
            for x in d["dropped_claims"]:
                st.markdown(f"- ~~{x['sentence']}~~ _({x['reason']})_")
    if d.get("closest_passages") and d["type"] == "abstain":
        st.caption("Closest passages checked: " + "; ".join(d["closest_passages"]))

    if d.get("follow_ups"):
        st.markdown("**You could also ask:**")
        cols = st.columns(len(d["follow_ups"]))
        for i, q in enumerate(d["follow_ups"]):
            if cols[i].button(q, key=f"fu-{idx}-{i}", use_container_width=True):
                st.session_state.pending = q
                st.rerun()

    lat = d.get("latency_ms", {})
    st.markdown(f"<span class='small'>Receipt <code>{d.get('receipt')}</code> · prompt {d.get('prompt_version')} · "
                f"{lat.get('total', '?')} ms · {d.get('disclaimer', '')}</span>", unsafe_allow_html=True)
    fb = st.columns([1, 1, 6])
    if fb[0].button("👍", key=f"up-{idx}"):
        send_feedback(d["request_id"], 1, "")
    if fb[1].button("👎", key=f"down-{idx}"):
        st.session_state[f"note-open-{idx}"] = True
    if st.session_state.get(f"note-open-{idx}"):
        note = fb[2].text_input("What was wrong?", key=f"note-{idx}")
        if fb[2].button("Send feedback", key=f"send-{idx}"):
            send_feedback(d["request_id"], -1, note)
            st.session_state[f"note-open-{idx}"] = False


def render_comparison_rows(rows: list[dict]):
    if not rows:
        st.info("No supported differences were found.")
        return
    h = st.columns([1.2, 2.5, 2.5, 2])
    for col, t in zip(h, ["Clause", "Document A", "Document B", "Difference"]):
        col.markdown(f"**{t}**")
    for r in rows:
        c = st.columns([1.2, 2.5, 2.5, 2])
        c[0].markdown(r["aspect"])
        c[1].markdown(f"<div class='cmpcell'>{r['a_text']}<br><span class='small'>[{r['cite_a']}]</span></div>",
                      unsafe_allow_html=True)
        c[2].markdown(f"<div class='cmpcell'>{r['b_text']}<br><span class='small'>[{r['cite_b']}]</span></div>",
                      unsafe_allow_html=True)
        c[3].markdown(f"**{r['difference']}**")


def send_feedback(request_id: str, rating: int, note: str):
    r = api("POST", "/feedback", json={"request_id": request_id, "rating": rating, "note": note or None})
    if r.status_code < 400:
        st.toast("Thanks, feedback recorded in the audit log.")
    else:
        st.toast(r.json().get("detail", "Feedback failed"))


# ---------------------------------------------------------------- pages
def page_ask():
    st.header("Ask a policy question")
    examples = ["When must travel expense claims be submitted?",
                "How did the claim deadline change between Travel Policy v1 and v2?",
                "Are exceptions automatically approved?",
                "How much can I claim for home office equipment?",
                "What is the limit?"]
    cols = st.columns(len(examples))
    for i, q in enumerate(examples):
        if cols[i].button(q, key=f"ex-{i}", use_container_width=True):
            st.session_state.pending = q
    chat = st.session_state.setdefault("chat", [])
    for i, (q, d) in enumerate(chat):
        with st.chat_message("user"):
            st.markdown(q)
        with st.chat_message("assistant"):
            render_answer(d, i)
    q = st.chat_input("Ask about travel, leave, remote work, IT security...")
    q = q or st.session_state.pop("pending", None)
    if q:
        with st.chat_message("user"):
            st.markdown(q)
        with st.chat_message("assistant"):
            with st.spinner("Searching the policies and checking citations..."):
                r = api("POST", "/ask", json={"question": q})
            if ok(r):
                chat.append((q, r.json()))
                st.rerun()


def doc_options() -> dict:
    r = api("GET", "/documents")
    if not ok(r):
        return {}
    return {f"{d['title']} · v{d['version']} · {d['status']}": d for d in r.json()}


def page_compare():
    st.header("Compare two documents or versions")
    opts = doc_options()
    if len(opts) < 2:
        st.info("You need access to at least two documents.")
        return
    keys = list(opts)
    ia = next((i for i, k in enumerate(keys) if "Travel Policy · v1" in k), 0)
    ib = next((i for i, k in enumerate(keys) if "Travel Policy · v2" in k), 1)
    c1, c2 = st.columns(2)
    a = c1.selectbox("Document A", keys, index=ia)
    b = c2.selectbox("Document B", keys, index=ib)
    topic = st.text_input("Topic (optional, e.g. 'claim deadline'; empty = all sections)", "")
    if st.button("Compare", type="primary"):
        with st.spinner("Comparing clauses..."):
            r = api("POST", "/compare", json={"doc_a": opts[a]["doc_id"], "doc_b": opts[b]["doc_id"],
                                              "topic": topic or None})
        if ok(r):
            d = r.json()
            st.caption(f"Topic: {d['topic']} · differences written by {d['model']}; numbers are checked against "
                       f"both clauses.")
            render_comparison_rows(d["rows"])


def page_documents():
    st.header("Documents")
    user = st.session_state.user
    r = api("GET", "/documents")
    if not ok(r):
        return
    docs = r.json()
    df = pd.DataFrame([{
        "Title": d["title"], "Version": d["version"], "Effective": d["effective_date"], "Status": d["status"],
        "Visible to": ", ".join(d["allowed_roles"]), "Type": d["file_type"], "Pages": d["num_pages"],
        "Chunks": d["num_chunks"], "Quarantined": d["quarantined_chunks"], "Publisher": d["publisher"],
        "SHA-256": d["file_sha256"][:16] + "…"} for d in docs])
    st.dataframe(df, use_container_width=True, hide_index=True)
    with st.expander("Inspect chunks and hashes"):
        sel = st.selectbox("Document", [f"{d['title']} v{d['version']}" for d in docs])
        d = docs[[f"{x['title']} v{x['version']}" for x in docs].index(sel)]
        rc = api("GET", f"/documents/{d['doc_id']}/chunks")
        if ok(rc):
            for c in rc.json():
                flag = f" · 🚫 quarantined ({c['quarantine_reason']})" if c["quarantined"] else ""
                st.markdown(f"**{c['section_path']}** · p.{c['page_start'] or 'n/a'} · `{c['sha256'][:16]}…`{flag}")
                st.caption(c["text"][:400])
    if user["role"] == "admin":
        st.subheader("Upload a policy")
        with st.form("upload", clear_on_submit=True):
            f = st.file_uploader("PDF, DOCX, TXT or MD", type=["pdf", "docx", "txt", "md"])
            c1, c2, c3 = st.columns(3)
            title = c1.text_input("Title (blank = from file)")
            version = c2.text_input("Version (blank = from file, else 'unknown')")
            eff = c3.text_input("Effective date YYYY-MM-DD (blank = from file)")
            c4, c5 = st.columns(2)
            policy_id = c4.text_input("Policy family id (same id links versions, e.g. acme-travel-policy)")
            publisher = c5.text_input("Publisher", "Acme Corp (synthetic)")
            roles = st.multiselect("Visible to roles", ["employee", "manager", "hr", "auditor", "admin"],
                                   default=["employee", "manager", "hr", "auditor", "admin"])
            if st.form_submit_button("Upload and index", type="primary") and f:
                data = {"title": title, "version": version, "effective_date": eff, "policy_id": policy_id,
                        "publisher": publisher, "allowed_roles": ",".join(roles)}
                with st.spinner("Parsing, chunking, scanning and indexing..."):
                    r = api("POST", "/ingest", files={"file": (f.name, f.getvalue())}, data=data)
                if ok(r):
                    res = r.json()
                    if res.get("duplicate"):
                        st.info("This exact file is already indexed (same SHA-256).")
                    else:
                        st.success(f"Indexed {res['title']} v{res['version']} ({res['status']}): {res['chunks']} chunks"
                                   + (f", {res['quarantined_chunks']} quarantined" if res['quarantined_chunks'] else ""))


def page_audit():
    st.header("Audit log")
    c1, c2 = st.columns([1, 3])
    if c1.button("Verify hash chain", type="primary"):
        v = api("GET", "/audit/verify").json()
        if v.get("ok"):
            c2.success(f"Chain intact: {v['rows']} rows. Head hash `{v['head_hash'][:24]}…` (export this daily).")
        else:
            c2.error(f"Chain broken at row {v.get('broken_at')}: {v.get('reason')}")
    event = st.selectbox("Event", ["ask", "all", "login", "login_refused_lwd", "lwd_change", "role_change", "ingest",
                                   "feedback", "replay", "compare"])
    r = api("GET", "/audit", params={"limit": 200, "event": None if event == "all" else event})
    if not ok(r):
        return
    rows = r.json()
    if not rows:
        st.info("No entries yet.")
        return
    table = []
    for e in rows:
        p = e["payload"]
        table.append({"id": e["id"], "time (UTC)": e["ts"][:19], "event": e["event"], "user": e["user_email"],
                      "role": e["role"], "question": p.get("question", ""), "type": p.get("type", ""),
                      "confidence": p.get("confidence"), "receipt": p.get("receipt"),
                      "feedback": (e.get("feedback") or {}).get("rating"), "row hash": e["row_hash"][:12]})
    st.dataframe(pd.DataFrame(table), use_container_width=True, hide_index=True)
    ask_ids = [e["id"] for e in rows if e["event"] == "ask"]
    if ask_ids:
        sel = st.selectbox("Inspect / replay answer", ask_ids)
        e = next(x for x in rows if x["id"] == sel)
        st.json(e["payload"], expanded=False)
        if st.button("Replay this answer from logged sources"):
            with st.spinner("Re-running generation on the logged passages..."):
                rr = api("POST", f"/audit/{sel}/replay")
            if ok(rr):
                d = rr.json()
                if not d.get("replayable"):
                    st.info(d.get("reason"))
                else:
                    (st.success if d["exact_match"] else st.warning)(
                        f"Receipt match: {d['exact_match']} · text similarity {d['similarity']:.0%} · "
                        f"model {d['model']} · prompt version matches: {d['prompt_version_matches']}")
                    a, b = st.columns(2)
                    a.markdown("**Original**")
                    a.write(d["original_answer"])
                    b.markdown("**Replayed**")
                    b.write(d["replayed_answer"])
                    st.dataframe(pd.DataFrame(d["chunk_hashes"]), hide_index=True)


def page_eval():
    import altair as alt

    st.header("Evaluation dashboard")
    st.caption("Run `python -m eval.run_eval` (see README) to add a run. Each run is stored with its build and model.")
    r = api("GET", "/eval/runs")
    if not ok(r):
        return
    runs = r.json()
    if not runs:
        st.info("No evaluation runs yet. Run: python -m eval.run_eval")
        return
    labels = {f"#{x['id']} · {x['ts'][:16]} · {x['build']} · {x['llm']}": x["id"] for x in runs}
    sel = st.selectbox("Run", list(labels))
    run = api("GET", f"/eval/runs/{labels[sel]}").json()
    s = run["summary"]
    m = st.columns(6)
    tiles = [("Recall@5", "recall_at_5"), ("MRR", "mrr"), ("Citation correct", "citation_correctness"),
             ("Answer accuracy", "answer_accuracy"), ("Abstention F1", "abstention_f1"),
             ("Restricted leaks", "restricted_leaks")]
    for col, (label, k) in zip(m, tiles):
        v = s.get(k)
        col.metric(label, "n/a" if v is None else (f"{v:.0%}" if isinstance(v, float) and k != "restricted_leaks" else v))
    m2 = st.columns(6)
    tiles2 = [("Faithfulness (verifier)", "faithfulness"), ("Version correct", "version_correctness"),
              ("Conflict flagged", "conflict_flag_rate"), ("False abstention", "false_abstention_rate"),
              ("Replay match", "replay_match_rate"), ("p50 latency (ms)", "latency_p50_ms")]
    for col, (label, k) in zip(m2, tiles2):
        v = s.get(k)
        col.metric(label, "n/a" if v is None else (f"{v:.0%}" if isinstance(v, float) and "latency" not in k else v))
    if s.get("ragas"):
        st.markdown("**Ragas** " + " · ".join(f"{k}: {v:.2f}" for k, v in s["ragas"].items() if v is not None))

    by_type = pd.DataFrame([{"type": k, "pass rate": v["pass_rate"], "n": v["n"]} for k, v in s["by_type"].items()])
    st.subheader("Pass rate by question type")
    chart = alt.Chart(by_type).mark_bar(color=ACCENT, cornerRadiusEnd=4, size=18).encode(
        x=alt.X("pass rate:Q", scale=alt.Scale(domain=[0, 1]), axis=alt.Axis(format="%", grid=True, title=None)),
        y=alt.Y("type:N", sort="-x", title=None),
        tooltip=["type", alt.Tooltip("pass rate:Q", format=".0%"), "n"])
    st.altair_chart(chart, use_container_width=True)

    if len(runs) > 1:
        st.subheader("Trend across builds")
        trend = pd.DataFrame([{"run": f"#{x['id']}", "answer accuracy": x["summary"].get("answer_accuracy")}
                              for x in reversed(runs)])
        line = alt.Chart(trend).mark_line(color=ACCENT, strokeWidth=2, point=alt.OverlayMarkDef(size=64)).encode(
            x=alt.X("run:N", sort=None, title=None),
            y=alt.Y("answer accuracy:Q", scale=alt.Scale(domain=[0, 1]), axis=alt.Axis(format="%", title=None)),
            tooltip=["run", alt.Tooltip("answer accuracy:Q", format=".0%")])
        st.altair_chart(line, use_container_width=True)

    st.subheader("Failures")
    fails = [d for d in run["details"] if not d["passed"]]
    if not fails:
        st.success("Every question passed.")
    for d in fails:
        with st.expander(f"{d['id']} · {d['type']} · {d['question']}"):
            st.markdown(f"**Expected:** {d['reference']}")
            st.markdown(f"**Got ({d['got_type']}):** {d['answer']}")
            st.markdown("**Why it failed:** " + "; ".join(d["fail_reasons"]))
            st.markdown("**Retrieved:** " + ", ".join(d.get("retrieved_labels", [])))
    with st.expander("All results (table)"):
        st.dataframe(pd.DataFrame([{k: v for k, v in d.items() if k not in ("retrieved_labels",)}
                                   for d in run["details"]]), use_container_width=True, hide_index=True)


def page_users():
    st.header("Users, roles and last working day")
    st.caption("Set a last working day only for employees who have resigned. Access ends at 23:59:59 on that day "
               "(company time zone). Bringing the date forward ends open sessions immediately.")
    r = api("GET", "/admin/users")
    if not ok(r):
        return
    users = r.json()
    st.dataframe(pd.DataFrame([{"email": u["email"], "name": u["name"], "role": u["role"],
                                "last working day": u["last_working_day"] or "-",
                                "days left": u["days_until_access_ends"], "active": u["active"]} for u in users]),
                 use_container_width=True, hide_index=True)
    emails = [u["email"] for u in users]
    sel = st.selectbox("User", emails)
    u = users[emails.index(sel)]
    c1, c2, c3 = st.columns(3)
    lwd = c1.date_input("Last working day", value=None if not u["last_working_day"] else
                        pd.to_datetime(u["last_working_day"]).date())
    if c2.button("Save LWD", type="primary"):
        if ok(api("PUT", f"/admin/users/{u['id']}/lwd",
                  json={"last_working_day": lwd.isoformat() if lwd else None})):
            st.success("Saved and written to the audit log.")
            st.rerun()
    if c3.button("Clear LWD (resignation withdrawn)"):
        if ok(api("PUT", f"/admin/users/{u['id']}/lwd", json={"last_working_day": None})):
            st.success("Cleared; access restored and logged.")
            st.rerun()
    if st.session_state.user["role"] == "admin":
        role = st.selectbox("Role", ["employee", "manager", "hr", "auditor", "admin"],
                            index=["employee", "manager", "hr", "auditor", "admin"].index(u["role"]))
        if st.button("Save role"):
            if ok(api("PUT", f"/admin/users/{u['id']}/role", json={"role": role})):
                st.success("Role saved (takes effect at the user's next sign-in).")
                st.rerun()


# ---------------------------------------------------------------- main
def main():
    if not st.session_state.get("token"):
        login_page()
        return
    me = api("GET", "/auth/me")
    if not ok(me):
        return
    user = me.json()
    st.session_state.user = user
    with st.sidebar:
        st.markdown(f"### {user['name']}")
        st.markdown(f"{user['email']}  \nRole: **{user['role']}**")
        if user.get("show_lwd_notice"):
            st.warning(f"Your access ends after your last working day, {user['last_working_day']} "
                       f"({user['days_until_access_ends']} day(s) left).")
        pages = {"Ask": page_ask, "Compare": page_compare, "Documents": page_documents}
        if user["role"] in ("auditor", "admin"):
            pages["Audit log"] = page_audit
            pages["Evaluation"] = page_eval
        if user["role"] in ("hr", "admin"):
            pages["Users & LWD"] = page_users
        choice = st.radio("Go to", list(pages), label_visibility="collapsed")
        st.divider()
        h = api("GET", "/health").json()
        llm = h.get("llm") or {}
        st.caption(f"LLM: {llm.get('provider')} {'✅' if llm.get('available') else '⚠️ ' + str(llm.get('detail'))}")
        st.caption(f"Embeddings: {(h.get('models') or {}).get('embedder')}")
        st.caption(f"Reranker: {(h.get('models') or {}).get('reranker')}")
        st.caption(f"Prompt guard: {h.get('prompt_guard')}")
        st.caption(f"{h.get('documents')} documents · {h.get('chunks')} chunks")
        if st.button("Sign out"):
            st.session_state.clear()
            st.rerun()
    pages[choice]()


main()
