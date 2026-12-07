"""Seed demo users (with roles and last-working-day examples) and ingest the sample policies.

Run:  python -m scripts.seed            (safe to re-run; existing users/files are skipped)
      python -m scripts.seed --reset    (deletes data/app.db and the vector index first)
"""
from __future__ import annotations

import shutil
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402
from app.config import ROLES, settings  # noqa: E402

DEMO_PASSWORD = "Demo@12345"
SAMPLES = ROOT / "data" / "sample_policies"
ACME = "Acme Corp (synthetic)"
ALL = ROLES

DOCS = [
    ("acme_travel_policy_v1.pdf", dict(policy_id="acme-travel-policy", publisher=ACME, allowed_roles=ALL)),
    ("acme_travel_policy_v2.pdf", dict(policy_id="acme-travel-policy", publisher=ACME, allowed_roles=ALL)),
    ("acme_remote_work_policy.docx", dict(publisher=ACME, allowed_roles=ALL)),
    ("acme_it_equipment_security_standard.md", dict(publisher=ACME, allowed_roles=ALL)),
    ("acme_leave_policy.txt", dict(publisher=ACME, allowed_roles=ALL)),
    ("acme_executive_compensation_guidelines.docx", dict(publisher=ACME, allowed_roles=["hr", "admin"])),
    ("acme_security_incident_response_sop.pdf", dict(publisher=ACME, allowed_roles=["manager", "auditor", "admin"])),
    ("acme_vendor_onboarding_note.md", dict(publisher=ACME, allowed_roles=ALL)),
    ("gitlab_travel_expense_policy_excerpt.md",
     dict(publisher="GitLab (public handbook, CC BY-SA 4.0)", allowed_roles=ALL)),
    ("gitlab_acceptable_use_policy_excerpt.md",
     dict(publisher="GitLab (public handbook, CC BY-SA 4.0)", allowed_roles=ALL)),
    ("basecamp_managing_work_devices.md", dict(publisher="37signals (public handbook)", allowed_roles=ALL)),
    ("basecamp_moonlighting.md", dict(publisher="37signals (public handbook)", allowed_roles=ALL)),
]


def demo_users():
    from app.security.auth import today

    t = today()
    return [
        # email, name, role, last_working_day, note
        ("admin@example.com", "Asha Admin", "admin", None, "administrator"),
        ("hr@example.com", "Harish HR", "hr", None, "HR: sees restricted HR documents, manages LWD"),
        ("auditor@example.com", "Anita Auditor", "auditor", None, "audit log, replay, eval dashboard"),
        ("manager@example.com", "Manoj Manager", "manager", None, "sees the incident SOP"),
        ("employee@example.com", "Esha Employee", "employee", None, "current employee, no LWD"),
        ("serving@example.com", "Sam Serving", "employee", (t + timedelta(days=5)).isoformat(),
         "resigned, still serving: allowed, notice shown"),
        ("leavestoday@example.com", "Lata Today", "employee", t.isoformat(), "leaves today: allowed until 23:59:59"),
        ("left@example.com", "Lee Left", "employee", (t - timedelta(days=3)).isoformat(), "resigned and left: blocked"),
    ]


def seed_users() -> None:
    from app.security.auth import create_user

    for email, name, role, lwd, _ in demo_users():
        if db.query_one("SELECT id FROM users WHERE email=?", (email,)):
            continue
        create_user(email, name, DEMO_PASSWORD, role, lwd)


def seed_docs() -> list[dict]:
    from app.ingestion.ingest import ingest_path
    from app.retrieval.index import INDEX

    if not (SAMPLES / "acme_travel_policy_v2.pdf").exists():
        from scripts.make_sample_docs import main as make

        make()
    from app.security.guardrails import prompt_guard

    prompt_guard.load()  # so the ingestion injection scan can use the classifier when available
    out = []
    for name, meta in DOCS:
        p = SAMPLES / name
        if p.exists():
            out.append(ingest_path(p, uploaded_by="seed", sync_index=False, **meta))
    INDEX.sync()
    return out


def seed_all() -> None:
    seed_users()
    for r in seed_docs():
        flag = f"  ({r['quarantined_chunks']} chunk(s) quarantined by injection scan)" if r.get("quarantined_chunks") else ""
        ver = f"v{r['version']}" if r["version"] != "unknown" else "(version unknown)"
        print(f"  {'=' if r.get('duplicate') else '+'} {r['title']} {ver}{flag}")


def main() -> None:
    if "--reset" in sys.argv:
        db.reset_connection()
        for p in (settings.db_path, Path(str(settings.db_path) + "-wal"), Path(str(settings.db_path) + "-shm")):
            if p.exists():
                p.unlink()
        shutil.rmtree(settings.chroma_dir, ignore_errors=True)
        shutil.rmtree(settings.upload_dir, ignore_errors=True)
        settings.chroma_dir.mkdir(parents=True, exist_ok=True)
        settings.upload_dir.mkdir(parents=True, exist_ok=True)
        print("Reset database, uploads and vector index.")
    print("Seeding users and sample policies (first run downloads small models, ~1-3 minutes)...")
    seed_all()
    print(f"\nDemo users (password for all: {DEMO_PASSWORD})")
    for email, _, role, lwd, note in demo_users():
        print(f"  {email:26} {role:9} LWD={lwd or '-':11} {note}")


if __name__ == "__main__":
    main()
