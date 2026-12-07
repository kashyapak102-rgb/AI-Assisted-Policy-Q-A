"""Login (bcrypt + PyJWT), roles and the last-working-day (LWD) module."""
from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import bcrypt
import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app import db
from app.audit import audit
from app.config import ROLES, settings

log = logging.getLogger("auth")
TZ = ZoneInfo(settings.company_timezone)
bearer = HTTPBearer(auto_error=False)

ACCESS_ENDED = "Your access to this system has ended."


# ---------------------------------------------------------------- passwords
def hash_password(pw: str) -> str:
    return bcrypt.hashpw(pw.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode()


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(pw.encode("utf-8"), hashed.encode())
    except ValueError:
        return False


# ---------------------------------------------------------------- LWD helpers
def today() -> date:
    return datetime.now(TZ).date()


def end_of_lwd(lwd: str) -> datetime:
    """23:59:59 on the LWD in the company time zone, as an aware UTC datetime."""
    d = date.fromisoformat(lwd)
    return datetime.combine(d, time(23, 59, 59), tzinfo=TZ).astimezone(timezone.utc)


def lwd_passed(lwd: str | None, on: date | None = None) -> bool:
    if not lwd:
        return False
    return (on or today()) > date.fromisoformat(lwd)


class BlockList:
    """In-memory set of user ids whose LWD has passed (or who are inactive). O(1) per request."""

    def __init__(self) -> None:
        self.ids: set[int] = set()

    def rebuild(self) -> None:
        rows = db.query("SELECT id, last_working_day, active FROM users")
        self.ids = {r["id"] for r in rows if not r["active"] or lwd_passed(r["last_working_day"])}

    def update_user(self, user_id: int) -> None:
        r = db.query_one("SELECT id, last_working_day, active FROM users WHERE id=?", (user_id,))
        if r and (not r["active"] or lwd_passed(r["last_working_day"])):
            self.ids.add(user_id)
        else:
            self.ids.discard(user_id)

    def __contains__(self, user_id: int) -> bool:
        return user_id in self.ids


blocklist = BlockList()


def deactivate_leavers() -> list[str]:
    """Daily job: mark accounts whose LWD has passed as inactive, and log each one."""
    changed = []
    for r in db.query("SELECT id, email, last_working_day FROM users WHERE active=1 AND last_working_day IS NOT NULL"):
        if lwd_passed(r["last_working_day"]):
            db.execute("UPDATE users SET active=0 WHERE id=?", (r["id"],))
            audit("lwd_deactivated", r["email"], None, {"last_working_day": r["last_working_day"]})
            changed.append(r["email"])
    blocklist.rebuild()
    return changed


async def daily_lwd_job() -> None:
    """asyncio background task: runs just after midnight (company time zone) every day."""
    while True:
        now = datetime.now(TZ)
        nxt = datetime.combine(now.date() + timedelta(days=1), time(0, 0, 5), tzinfo=TZ)
        await asyncio.sleep(max(1.0, (nxt - now).total_seconds()))
        try:
            changed = deactivate_leavers()
            log.info("Daily LWD job: deactivated %s", changed)
        except Exception:  # keep the loop alive
            log.exception("Daily LWD job failed")


# ---------------------------------------------------------------- tokens
def issue_token(user: dict) -> tuple[str, datetime]:
    now = datetime.now(timezone.utc)
    exp = now + timedelta(minutes=settings.jwt_minutes)
    if user.get("last_working_day"):
        exp = min(exp, end_of_lwd(user["last_working_day"]))  # no token outlives the LWD
    payload = {"sub": str(user["id"]), "email": user["email"], "role": user["role"], "iat": now, "exp": exp}
    return jwt.encode(payload, settings.jwt_secret, algorithm="HS256"), exp


def email_allowed(email: str) -> bool:
    return email.lower().rsplit("@", 1)[-1] in settings.allowed_email_domains


def login(email: str, password: str) -> dict:
    email = email.strip().lower()
    user = db.query_one("SELECT * FROM users WHERE email=?", (email,))
    if not user or not verify_password(password, user["password_hash"]):
        audit("login_failed", email, None, {})
        raise HTTPException(401, "Invalid email or password.")
    if lwd_passed(user["last_working_day"]) or not user["active"]:
        audit("login_refused_lwd", email, user["role"], {"last_working_day": user["last_working_day"]})
        raise HTTPException(403, ACCESS_ENDED)
    token, exp = issue_token(user)
    audit("login", email, user["role"], {})
    return {"access_token": token, "token_type": "bearer", "expires_at": exp.isoformat(), "user": public_user(user)}


def public_user(user: dict) -> dict:
    lwd = user.get("last_working_day")
    days_left = (date.fromisoformat(lwd) - today()).days if lwd else None
    return {
        "id": user["id"],
        "email": user["email"],
        "name": user["name"],
        "role": user["role"],
        "last_working_day": lwd,
        "days_until_access_ends": days_left,
        "show_lwd_notice": days_left is not None and 0 <= days_left <= 7,
        "active": bool(user["active"]),
    }


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        raise HTTPException(401, "Session expired. Please sign in again.")
    except jwt.InvalidTokenError:
        raise HTTPException(401, "Invalid token.")


def current_user(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(bearer)) -> dict:
    if creds is None:
        raise HTTPException(401, "Not signed in.")
    payload = decode_token(creds.credentials)
    uid = int(payload["sub"])
    if uid in blocklist:  # LWD passed or brought forward: stop open sessions at once
        raise HTTPException(403, ACCESS_ENDED)
    user = {"id": uid, "email": payload["email"], "role": payload["role"]}
    request.state.user = user
    return user


def require_roles(*roles: str):
    def dep(user: dict = Depends(current_user)) -> dict:
        if user["role"] not in roles:
            raise HTTPException(403, f"This action needs one of the roles: {', '.join(roles)}.")
        return user

    return dep


# ---------------------------------------------------------------- user admin
def create_user(email: str, name: str, password: str, role: str = "employee", lwd: str | None = None) -> int:
    email = email.strip().lower()
    if not email_allowed(email):
        raise HTTPException(400, "Only company email addresses may register.")
    if role not in ROLES:
        raise HTTPException(400, f"Unknown role {role}.")
    if len(password) < 8:
        raise HTTPException(400, "Password must be at least 8 characters.")
    if db.query_one("SELECT id FROM users WHERE email=?", (email,)):
        raise HTTPException(409, "User already exists.")
    uid = db.execute(
        "INSERT INTO users(email, name, password_hash, role, last_working_day) VALUES (?,?,?,?,?)",
        (email, name, hash_password(password), role, lwd),
    )
    blocklist.update_user(uid)
    return uid


def set_lwd(user_id: int, lwd: str | None, actor: dict) -> dict:
    if lwd:
        date.fromisoformat(lwd)  # validate
    before = db.query_one("SELECT * FROM users WHERE id=?", (user_id,))
    if not before:
        raise HTTPException(404, "User not found.")
    active = 0 if lwd_passed(lwd) else 1
    db.execute("UPDATE users SET last_working_day=?, active=? WHERE id=?", (lwd, active, user_id))
    blocklist.update_user(user_id)
    audit(
        "lwd_change" if lwd else "lwd_cleared",
        actor["email"],
        actor["role"],
        {"target": before["email"], "old": before["last_working_day"], "new": lwd},
    )
    return public_user(db.query_one("SELECT * FROM users WHERE id=?", (user_id,)))


def set_role(user_id: int, role: str, actor: dict) -> dict:
    if role not in ROLES:
        raise HTTPException(400, f"Unknown role {role}.")
    before = db.query_one("SELECT * FROM users WHERE id=?", (user_id,))
    if not before:
        raise HTTPException(404, "User not found.")
    db.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))
    audit("role_change", actor["email"], actor["role"], {"target": before["email"], "old": before["role"], "new": role})
    return public_user(db.query_one("SELECT * FROM users WHERE id=?", (user_id,)))
