import csv
import io
import os
import sqlite3
import time
import uuid
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Any

from db import hash_password, normalize_location, utc_now_iso, verify_password

PRIORITIES = ("Low", "Medium", "High")
STATUSES = ("Open", "Assigned", "In Progress", "Resolved", "Rejected", "Cancelled")
ACTIVE_STATUSES = ("Open", "Assigned", "In Progress")

ROLE_REDIRECT = {
    "reporter": "/reporter",
    "technician": "/technician",
    "admin": "/admin",
}

def get_session_ttl_hours() -> float:
    try:
        return float(os.environ.get("SESSION_TTL_HOURS", "24"))
    except ValueError:
        return 24.0


_FAILED_LOGINS: dict[str, list[float]] = defaultdict(list)
RATE_LIMIT_MAX = int(os.environ.get("LOGIN_RATE_LIMIT_MAX", "10"))
RATE_LIMIT_WINDOW = int(os.environ.get("LOGIN_RATE_LIMIT_WINDOW_SEC", "60"))


def _check_rate_limit(key: str) -> None:
    now = time.monotonic()
    recent = [t for t in _FAILED_LOGINS[key] if now - t < RATE_LIMIT_WINDOW]
    _FAILED_LOGINS[key] = recent
    if len(recent) >= RATE_LIMIT_MAX:
        raise ServiceError(429, "Too many failed login attempts. Please wait a minute and try again.")


def _record_login_failure(key: str) -> None:
    _FAILED_LOGINS[key].append(time.monotonic())


def _clear_login_failures(key: str) -> None:
    _FAILED_LOGINS.pop(key, None)

DEFAULT_SLA_HOURS = {
    "High": 4.0,
    "Medium": 24.0,
    "Low": 72.0,
}

ALLOWED_ATTACHMENT_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_ATTACHMENT_MIMES = {"image/jpeg", "image/png", "image/webp"}
MAX_ATTACHMENT_BYTES = 3 * 1024 * 1024  # 3 MB

TRANSITIONS: dict[tuple[str, str], dict[str, Any]] = {
    ("Open", "Assigned"): {
        "roles": {"admin"},
        "require_assigned_tech": False,
        "require_note": False,
        "clear_technician": False,
        "resolve": False,
    },
    ("Assigned", "In Progress"): {
        "roles": {"technician", "admin"},
        "require_assigned_tech": True,
        "require_note": False,
        "clear_technician": False,
        "resolve": False,
    },
    ("In Progress", "Resolved"): {
        "roles": {"technician", "admin"},
        "require_assigned_tech": True,
        "require_note": True,
        "clear_technician": False,
        "resolve": True,
    },
    ("Assigned", "Open"): {
        "roles": {"admin"},
        "require_assigned_tech": False,
        "require_note": True,
        "clear_technician": True,
        "resolve": False,
    },
    ("In Progress", "Open"): {
        "roles": {"admin"},
        "require_assigned_tech": False,
        "require_note": True,
        "clear_technician": True,
        "resolve": False,
    },
    ("Open", "Rejected"): {
        "roles": {"admin"},
        "require_assigned_tech": False,
        "require_note": True,
        "clear_technician": True,
        "resolve": False,
    },
    ("Assigned", "Rejected"): {
        "roles": {"admin"},
        "require_assigned_tech": False,
        "require_note": True,
        "clear_technician": True,
        "resolve": False,
    },
    ("In Progress", "Rejected"): {
        "roles": {"admin"},
        "require_assigned_tech": False,
        "require_note": True,
        "clear_technician": True,
        "resolve": False,
    },
    ("Open", "Cancelled"): {
        "roles": {"reporter", "admin"},
        "require_owner": True,
        "require_assigned_tech": False,
        "require_note": False,
        "clear_technician": True,
        "resolve": False,
    },
    ("Assigned", "Cancelled"): {
        "roles": {"reporter", "admin"},
        "require_owner": True,
        "require_assigned_tech": False,
        "require_note": False,
        "clear_technician": True,
        "resolve": False,
    },
}


class ServiceError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def _parse_iso(dt_str: str) -> datetime:
    dt = datetime.fromisoformat(dt_str)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def get_sla_map(conn: sqlite3.Connection) -> dict[str, float]:
    rows = conn.execute("SELECT priority, target_hours FROM sla_config").fetchall()
    sla = dict(DEFAULT_SLA_HOURS)
    for r in rows:
        sla[r["priority"]] = float(r["target_hours"])
    return sla


def _compute_sla_fields(
    ticket: dict[str, Any],
    sla_map: dict[str, float],
    now: datetime | None = None,
) -> tuple[str, float | None, bool]:
    ref_now = now or datetime.now(timezone.utc)
    created_dt = _parse_iso(ticket["created_at"])
    target_hours = sla_map.get(ticket["priority"], DEFAULT_SLA_HOURS[ticket["priority"]])
    due_dt = _parse_iso(ticket["sla_due_at"]) if ticket.get("sla_due_at") else (created_dt + timedelta(hours=target_hours))

    if ticket["status"] in ("Resolved", "Rejected", "Cancelled"):
        return due_dt.isoformat(), 0.0, False

    remaining_hours = round((due_dt - ref_now).total_seconds() / 3600.0, 2)
    overdue = remaining_hours < 0
    return due_dt.isoformat(), remaining_hours, overdue


def is_overdue(ticket: dict[str, Any] | sqlite3.Row, now: datetime | None = None, sla_map: dict[str, float] | None = None) -> bool:
    t = dict(ticket)
    if t["status"] in ("Resolved", "Rejected", "Cancelled"):
        return False
    ref_now = now or datetime.now(timezone.utc)
    created_dt = _parse_iso(t["created_at"])
    smap = sla_map or DEFAULT_SLA_HOURS
    threshold = smap.get(t["priority"], DEFAULT_SLA_HOURS[t["priority"]])
    age_hours = (ref_now - created_dt).total_seconds() / 3600.0
    return age_hours > threshold


def _enrich_ticket(row: sqlite3.Row, sla_map: dict[str, float], now: datetime | None = None) -> dict[str, Any]:
    data = dict(row)
    due_iso, remaining_hrs, overdue = _compute_sla_fields(data, sla_map, now=now)
    data["sla_due_at"] = due_iso
    data["remaining_hours"] = remaining_hrs
    data["overdue"] = overdue
    return data


def _check_ticket_access(user: dict[str, Any], ticket: dict[str, Any] | sqlite3.Row) -> None:
    role = user["role"]
    if role == "admin":
        return
    if role == "reporter" and ticket["reporter_id"] == user["user_id"]:
        return
    if role == "technician" and ticket["technician_id"] == user["user_id"]:
        return
    raise ServiceError(403, "You do not have permission to access this ticket")


def _notify(
    conn: sqlite3.Connection,
    user_id: int,
    ticket_id: str | None,
    event_type: str,
    message: str,
    now_iso: str,
) -> None:
    conn.execute(
        """
        INSERT INTO notifications (user_id, ticket_id, event_type, message, is_read, created_at)
        VALUES (?, ?, ?, ?, 0, ?)
        """,
        (user_id, ticket_id, event_type, message, now_iso),
    )


def _notify_admins(
    conn: sqlite3.Connection,
    ticket_id: str | None,
    event_type: str,
    message: str,
    now_iso: str,
    exclude_user_ids: set[int] | None = None,
) -> None:
    admins = conn.execute(
        "SELECT user_id FROM users WHERE role = 'admin' AND approved = 1 AND is_active = 1"
    ).fetchall()
    excluded = exclude_user_ids or set()
    for a in admins:
        if a["user_id"] not in excluded:
            _notify(conn, a["user_id"], ticket_id, event_type, message, now_iso)


def _notify_active_technicians(
    conn: sqlite3.Connection,
    ticket_id: str | None,
    event_type: str,
    message: str,
    now_iso: str,
) -> None:
    techs = conn.execute(
        "SELECT user_id FROM users WHERE role = 'technician' AND approved = 1 AND is_active = 1"
    ).fetchall()
    for t in techs:
        _notify(conn, t["user_id"], ticket_id, event_type, message, now_iso)


def _audit(
    conn: sqlite3.Connection,
    actor_id: int,
    action: str,
    target_type: str,
    target_id: str,
    details: str,
    now_iso: str,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_logs (actor_id, action, target_type, target_id, details, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (actor_id, action, target_type, str(target_id), details, now_iso),
    )


def _active_category_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM categories WHERE is_active = 1").fetchall()
    return {r["name"] for r in rows}


def signup_reporter(
    conn: sqlite3.Connection,
    name: str,
    email: str,
    password: str,
    department: str | None = None,
) -> dict[str, Any]:
    clean_name = (name or "").strip()
    clean_email = (email or "").strip().lower()
    clean_dept = (department or "").strip() or "General"

    if not clean_name:
        raise ServiceError(400, "Name is required")
    if not clean_email or "@" not in clean_email:
        raise ServiceError(400, "A valid email is required")
    if not password or len(password) < 4:
        raise ServiceError(400, "Password must be at least 4 characters")

    base_username = "".join(ch for ch in clean_email.split("@")[0] if ch.isalnum() or ch in "._-")
    if len(base_username) < 3:
        base_username = f"user_{uuid.uuid4().hex[:6]}"
    username = base_username

    pw_hash = hash_password(password)
    now_iso = utc_now_iso()
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT user_id FROM users WHERE LOWER(email) = ?",
            (clean_email,),
        ).fetchone()
        if existing:
            conn.execute("ROLLBACK")
            raise ServiceError(409, "An account with this email already exists")

        if conn.execute("SELECT user_id FROM users WHERE LOWER(username) = ?", (username.lower(),)).fetchone():
            username = f"{base_username}_{uuid.uuid4().hex[:4]}"

        cur = conn.execute(
            """
            INSERT INTO users (name, email, username, password_hash, role, department, approved, is_active, created_at)
            VALUES (?, ?, ?, ?, 'reporter', ?, 1, 1, ?)
            """,
            (clean_name, clean_email, username, pw_hash, clean_dept, now_iso),
        )
        user_id = cur.lastrowid
        conn.execute("COMMIT")
    except ServiceError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    return {
        "user_id": user_id,
        "name": clean_name,
        "email": clean_email,
        "username": username,
        "role": "reporter",
        "department": clean_dept,
        "message": "Reporter account created successfully",
    }


def register_user(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    name = (payload.get("name") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    department = (payload.get("department") or "").strip() or "General"
    role = (payload.get("role") or "reporter").strip().lower()
    invite_code = (payload.get("invite_code") or "").strip()

    if not name:
        raise ServiceError(400, "Name is required")
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        raise ServiceError(400, "A valid email is required")
    if len(username) < 3:
        raise ServiceError(400, "Username must be at least 3 characters")
    if len(password) < 6:
        raise ServiceError(400, "Password must be at least 6 characters")
    if role not in ("reporter", "student"):
        raise ServiceError(403, "Only student self-registration is allowed. Technician and Admin accounts are managed by the administrator.")
    role = "reporter"

    approved = 0 if role == "technician" else 1
    pw_hash = hash_password(password)
    now_dt = datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = now_dt.isoformat()
    expires_iso = (now_dt + timedelta(hours=get_session_ttl_hours())).isoformat()
    token = uuid.uuid4().hex if approved == 1 else None

    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        dup = conn.execute(
            "SELECT email, username FROM users WHERE LOWER(email) = ? OR LOWER(username) = ?",
            (email, username.lower()),
        ).fetchone()
        if dup:
            conn.execute("ROLLBACK")
            if dup["email"].lower() == email:
                raise ServiceError(409, "An account with this email already exists")
            raise ServiceError(409, "This username is already taken")

        cur = conn.execute(
            """
            INSERT INTO users (name, email, username, password_hash, role, department, approved, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
            """,
            (name, email, username, pw_hash, role, department, approved, now_iso),
        )
        user_id = cur.lastrowid
        if token:
            conn.execute(
                "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user_id, now_iso, expires_iso),
            )
        if role == "technician":
            _notify_admins(
                conn,
                None,
                "technician_request",
                f"New technician registration request from {name} ({department}).",
                now_iso,
            )
        conn.execute("COMMIT")
    except ServiceError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    user_obj = {
        "user_id": user_id,
        "name": name,
        "email": email,
        "username": username,
        "role": role,
        "department": department,
        "approved": bool(approved),
        "is_active": True,
    }

    if role == "technician":
        return {
            "user": user_obj,
            "role": role,
            "approved": False,
            "message": "Waiting for admin approval",
        }

    return {
        "token": token,
        "role": role,
        "name": name,
        "redirect_url": ROLE_REDIRECT[role],
        "user": user_obj,
        "approved": True,
        "message": f"{role.capitalize()} account created successfully",
    }


def register_student(conn: sqlite3.Connection, payload: dict[str, Any]) -> dict[str, Any]:
    name = (payload.get("name") or "").strip()
    username = (payload.get("username") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    password = payload.get("password") or ""
    confirm_password = payload.get("confirm_password") or ""
    department = (payload.get("department") or "").strip()
    year = (payload.get("year") or "").strip()

    if not name:
        raise ServiceError(400, "Full name is required")
    if len(username) < 3:
        raise ServiceError(400, "Username must be at least 3 characters")
    if not email or "@" not in email or "." not in email.split("@")[-1]:
        raise ServiceError(400, "A valid email is required")
    if len(password) < 6:
        raise ServiceError(400, "Password must be at least 6 characters")
    if password != confirm_password:
        raise ServiceError(400, "Passwords do not match")
    if not department:
        raise ServiceError(400, "Department is required")
    if not year:
        raise ServiceError(400, "Year is required")

    pw_hash = hash_password(password)
    now_dt = datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = now_dt.isoformat()
    expires_iso = (now_dt + timedelta(hours=get_session_ttl_hours())).isoformat()
    token = uuid.uuid4().hex

    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        dup = conn.execute(
            "SELECT email, username FROM users WHERE LOWER(email) = ? OR LOWER(username) = ?",
            (email, username.lower()),
        ).fetchone()
        if dup:
            conn.execute("ROLLBACK")
            if dup["email"].lower() == email:
                raise ServiceError(409, "An account with this email already exists")
            raise ServiceError(409, "This username is already taken")

        cur = conn.execute(
            """
            INSERT INTO users (name, email, username, password_hash, role, department, approved, is_active, year, created_at)
            VALUES (?, ?, ?, ?, 'reporter', ?, 1, 1, ?, ?)
            """,
            (name, email, username, pw_hash, department, year, now_iso),
        )
        user_id = cur.lastrowid
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, user_id, now_iso, expires_iso),
        )
        conn.execute("COMMIT")
    except ServiceError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    user_obj = {
        "user_id": user_id,
        "name": name,
        "email": email,
        "username": username,
        "role": "reporter",
        "department": department,
        "year": year,
        "approved": True,
        "is_active": True,
    }
    return {
        "token": token,
        "role": "reporter",
        "name": name,
        "redirect_url": "/reporter",
        "user": user_obj,
        "message": "Student account created successfully",
    }


def login_user(
    conn: sqlite3.Connection,
    identifier: str,
    password: str,
    portal: str | None = None,
    client_ip: str = "local",
) -> dict[str, Any]:
    clean_id = (identifier or "").strip().lower()
    rate_key = f"{client_ip}:{clean_id}"
    _check_rate_limit(rate_key)
    if not clean_id or not password:
        _record_login_failure(rate_key)
        raise ServiceError(401, "Invalid credentials")

    row = conn.execute(
        """
        SELECT user_id, name, email, username, password_hash, role, department, approved, is_active
        FROM users
        WHERE LOWER(email) = ? OR LOWER(username) = ?
        """,
        (clean_id, clean_id),
    ).fetchone()
    if not row or not verify_password(password, row["password_hash"]):
        _record_login_failure(rate_key)
        raise ServiceError(401, "Invalid email/username or password")

    _clear_login_failures(rate_key)

    if row["approved"] != 1:
        if row["role"] == "technician":
            raise ServiceError(403, "Your technician account is awaiting admin approval.")
        raise ServiceError(403, "Account is waiting for admin approval")
    if row["is_active"] != 1:
        raise ServiceError(403, "Account has been deactivated by an administrator")

    if portal and row["role"] != portal:
        raise ServiceError(403, f"Please use the {row['role']} portal")

    token = uuid.uuid4().hex
    now_dt = datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = now_dt.isoformat()
    expires_iso = (now_dt + timedelta(hours=get_session_ttl_hours())).isoformat()
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "INSERT INTO sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, row["user_id"], now_iso, expires_iso),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    return {
        "token": token,
        "role": row["role"],
        "name": row["name"],
        "redirect_url": ROLE_REDIRECT[row["role"]],
        "user": {
            "user_id": row["user_id"],
            "name": row["name"],
            "email": row["email"],
            "username": row["username"],
            "role": row["role"],
            "department": row["department"],
            "approved": bool(row["approved"]),
            "is_active": bool(row["is_active"]),
        },
    }


def logout_token(conn: sqlite3.Connection, token: str | None) -> dict[str, Any]:
    if token:
        conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
        conn.commit()
    return {"message": "Logged out"}


def authenticate_token(conn: sqlite3.Connection, token: str | None) -> dict[str, Any]:
    if not token:
        raise ServiceError(401, "Missing authentication token")
    row = conn.execute(
        """
        SELECT s.expires_at,
               u.user_id, u.name, u.email, u.username, u.role, u.department, u.approved, u.is_active, u.year
        FROM sessions s
        JOIN users u ON s.user_id = u.user_id
        WHERE s.token = ?
        """,
        (token,),
    ).fetchone()
    if not row:
        raise ServiceError(401, "Invalid or expired authentication token")
    if row["expires_at"]:
        if datetime.now(timezone.utc) > _parse_iso(row["expires_at"]):
            conn.execute("DELETE FROM sessions WHERE token = ?", (token,))
            conn.commit()
            raise ServiceError(401, "Session expired. Please log in again.")
    if row["approved"] != 1:
        raise ServiceError(403, "Account is not approved")
    if row["is_active"] != 1:
        raise ServiceError(403, "Account is deactivated")
    user = dict(row)
    user.pop("expires_at", None)
    return user


def create_ticket(conn: sqlite3.Connection, user: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    required_fields = ("title", "description", "category", "priority", "location")
    cleaned: dict[str, str] = {}
    for field in required_fields:
        val = payload.get(field)
        if not isinstance(val, str) or not val.strip():
            raise ServiceError(400, f"Field '{field}' is required")
        cleaned[field] = val.strip()

    dept = payload.get("department")
    if dept is None or (isinstance(dept, str) and not dept.strip()):
        cleaned["department"] = user["department"]
    elif isinstance(dept, str):
        cleaned["department"] = dept.strip()
    else:
        raise ServiceError(400, "Field 'department' must be a string")

    building = (payload.get("building") or "").strip() if isinstance(payload.get("building"), str) else ""
    floor = (payload.get("floor") or "").strip() if isinstance(payload.get("floor"), str) else ""
    room = (payload.get("room") or "").strip() if isinstance(payload.get("room"), str) else ""

    valid_categories = _active_category_names(conn)
    if cleaned["category"] not in valid_categories:
        raise ServiceError(400, f"Invalid category. Must be one of: {', '.join(sorted(valid_categories))}")
    if cleaned["priority"] not in PRIORITIES:
        raise ServiceError(400, f"Invalid priority. Must be one of: {', '.join(PRIORITIES)}")

    location_norm = normalize_location(cleaned["location"])
    if not location_norm:
        raise ServiceError(400, "Location must contain alphanumeric characters")

    sla_map = get_sla_map(conn)
    now_dt = datetime.now(timezone.utc).replace(microsecond=0)
    now_iso = now_dt.isoformat()
    sla_due_at = (now_dt + timedelta(hours=sla_map[cleaned["priority"]])).isoformat()

    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        max_num = conn.execute(
            "SELECT COALESCE(MAX(CAST(SUBSTR(ticket_id, 5) AS INTEGER)), 0) FROM tickets WHERE ticket_id LIKE 'TKT-%'"
        ).fetchone()[0]
        ticket_id = f"TKT-{int(max_num) + 1}"

        conn.execute(
            """
            INSERT INTO tickets (
                ticket_id, title, description, category, priority,
                location, location_norm, building, floor, room, department,
                reporter_id, technician_id, status, sla_due_at,
                created_at, updated_at, resolved_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 'Open', ?, ?, ?, NULL)
            """,
            (
                ticket_id,
                cleaned["title"],
                cleaned["description"],
                cleaned["category"],
                cleaned["priority"],
                cleaned["location"],
                location_norm,
                building,
                floor,
                room,
                cleaned["department"],
                user["user_id"],
                sla_due_at,
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            """
            INSERT INTO ticket_history (ticket_id, changed_by, old_status, new_status, note, changed_at)
            VALUES (?, ?, NULL, 'Open', 'Ticket created', ?)
            """,
            (ticket_id, user["user_id"], now_iso),
        )
        _notify_admins(
            conn,
            ticket_id,
            "ticket_created",
            f"New {cleaned['priority']} priority ticket {ticket_id}: {cleaned['title']}",
            now_iso,
        )
        _notify_active_technicians(
            conn,
            ticket_id,
            "ticket_created",
            f"New unassigned {cleaned['priority']} ticket {ticket_id}: {cleaned['title']}",
            now_iso,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    return {
        "ticket_id": ticket_id,
        "status": "Open",
        "sla_due_at": sla_due_at,
        "message": f"Ticket {ticket_id} created successfully",
    }


def update_ticket_by_reporter(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    ticket_id: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    if not ticket:
        raise ServiceError(404, f"Ticket '{ticket_id}' not found")
    if user["role"] != "admin" and ticket["reporter_id"] != user["user_id"]:
        raise ServiceError(403, "Only the ticket reporter can edit this complaint")
    if ticket["status"] != "Open":
        raise ServiceError(400, "Only Open tickets can be edited")

    title = (payload.get("title") or ticket["title"]).strip()
    description = (payload.get("description") or ticket["description"]).strip()
    category = (payload.get("category") or ticket["category"]).strip()
    priority = (payload.get("priority") or ticket["priority"]).strip()
    location = (payload.get("location") or ticket["location"]).strip()
    building = (payload.get("building") if payload.get("building") is not None else ticket["building"]).strip()
    floor = (payload.get("floor") if payload.get("floor") is not None else ticket["floor"]).strip()
    room = (payload.get("room") if payload.get("room") is not None else ticket["room"]).strip()
    department = (payload.get("department") or ticket["department"]).strip()

    if not title or not description or not location:
        raise ServiceError(400, "Title, description, and location cannot be empty")
    if category not in _active_category_names(conn):
        raise ServiceError(400, "Invalid category")
    if priority not in PRIORITIES:
        raise ServiceError(400, "Invalid priority")

    sla_map = get_sla_map(conn)
    created_dt = _parse_iso(ticket["created_at"])
    sla_due_at = (created_dt + timedelta(hours=sla_map[priority])).isoformat()
    now_iso = utc_now_iso()

    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE tickets
            SET title = ?, description = ?, category = ?, priority = ?,
                location = ?, location_norm = ?, building = ?, floor = ?, room = ?,
                department = ?, sla_due_at = ?, updated_at = ?
            WHERE ticket_id = ? AND status = 'Open'
            """,
            (
                title,
                description,
                category,
                priority,
                location,
                normalize_location(location),
                building,
                floor,
                room,
                department,
                sla_due_at,
                now_iso,
                ticket_id,
            ),
        )
        conn.execute(
            """
            INSERT INTO ticket_history (ticket_id, changed_by, old_status, new_status, note, changed_at)
            VALUES (?, ?, 'Open', 'Open', 'Complaint details updated by reporter', ?)
            """,
            (ticket_id, user["user_id"], now_iso),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    return get_ticket_detail(conn, user, ticket_id)


def list_tickets(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    department: str | None = None,
    priority: str | None = None,
    category: str | None = None,
    status: str | None = None,
    technician_id: int | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    q: str | None = None,
    sort_by: str | None = None,
    limit: int | None = None,
    offset: int = 0,
    overdue_only: bool = False,
) -> list[dict[str, Any]]:
    query = """
        SELECT t.*,
               r.name AS reporter_name,
               r.email AS reporter_email,
               r.department AS reporter_department,
               tech.name AS technician_name,
               tech.email AS technician_email
        FROM tickets t
        JOIN users r ON t.reporter_id = r.user_id
        LEFT JOIN users tech ON t.technician_id = tech.user_id
        WHERE 1=1
    """
    params: list[Any] = []

    if user["role"] == "reporter":
        query += " AND t.reporter_id = ?"
        params.append(user["user_id"])
    elif user["role"] == "technician":
        query += " AND t.technician_id = ?"
        params.append(user["user_id"])

    if department:
        query += " AND t.department = ?"
        params.append(department)
    if priority:
        query += " AND t.priority = ?"
        params.append(priority)
    if category:
        query += " AND t.category = ?"
        params.append(category)
    if status:
        query += " AND t.status = ?"
        params.append(status)
    if technician_id is not None and user["role"] == "admin":
        query += " AND t.technician_id = ?"
        params.append(technician_id)
    if date_from:
        query += " AND substr(t.created_at, 1, 10) >= ?"
        params.append(date_from)
    if date_to:
        query += " AND substr(t.created_at, 1, 10) <= ?"
        params.append(date_to)
    if q:
        like_q = f"%{q.strip()}%"
        query += " AND (t.ticket_id LIKE ? OR t.title LIKE ? OR t.description LIKE ? OR t.location LIKE ?)"
        params.extend([like_q, like_q, like_q, like_q])

    if sort_by == "priority":
        query += " ORDER BY CASE t.priority WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END, t.created_at DESC"
    elif sort_by == "oldest":
        query += " ORDER BY t.created_at ASC"
    else:
        query += " ORDER BY t.created_at DESC, t.ticket_id DESC"

    if limit is not None and limit > 0:
        query += " LIMIT ? OFFSET ?"
        params.extend([limit, max(0, offset)])

    rows = conn.execute(query, params).fetchall()
    now = datetime.now(timezone.utc)
    sla_map = get_sla_map(conn)
    enriched = [_enrich_ticket(row, sla_map, now=now) for row in rows]
    if overdue_only:
        return [t for t in enriched if t["overdue"]]
    return enriched


def list_unassigned_tickets(conn: sqlite3.Connection, user: dict[str, Any]) -> list[dict[str, Any]]:
    if user["role"] not in ("technician", "admin"):
        raise ServiceError(403, "Only technicians and admins can view the unassigned queue")
    rows = conn.execute(
        """
        SELECT t.*, r.name AS reporter_name, r.department AS reporter_department, NULL AS technician_name
        FROM tickets t
        JOIN users r ON t.reporter_id = r.user_id
        WHERE t.status = 'Open' AND t.technician_id IS NULL
        ORDER BY CASE t.priority WHEN 'High' THEN 1 WHEN 'Medium' THEN 2 ELSE 3 END, t.created_at DESC
        """
    ).fetchall()
    now = datetime.now(timezone.utc)
    sla_map = get_sla_map(conn)
    return [_enrich_ticket(row, sla_map, now=now) for row in rows]


def check_duplicate_location(conn: sqlite3.Connection, location: str) -> dict[str, Any]:
    loc_norm = normalize_location(location or "")
    if not loc_norm:
        return {"duplicate_warning": False, "message": "", "matches": []}

    rows = conn.execute(
        """
        SELECT ticket_id, title, category, priority, location, department, status, created_at
        FROM tickets
        WHERE status = 'Open' AND location_norm = ?
        ORDER BY created_at DESC
        """,
        (loc_norm,),
    ).fetchall()
    matches = [dict(r) for r in rows]
    if matches:
        return {
            "duplicate_warning": True,
            "message": f"Found {len(matches)} open ticket(s) at a matching location.",
            "matches": matches,
        }
    return {
        "duplicate_warning": False,
        "message": "No open duplicate tickets at this location.",
        "matches": [],
    }


def get_ticket_detail(conn: sqlite3.Connection, user: dict[str, Any], ticket_id: str) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT t.*,
               r.name AS reporter_name,
               r.email AS reporter_email,
               r.department AS reporter_department,
               tech.name AS technician_name,
               tech.email AS technician_email,
               tech.department AS technician_department
        FROM tickets t
        JOIN users r ON t.reporter_id = r.user_id
        LEFT JOIN users tech ON t.technician_id = tech.user_id
        WHERE t.ticket_id = ?
        """,
        (ticket_id,),
    ).fetchone()
    if not row:
        raise ServiceError(404, f"Ticket '{ticket_id}' not found")

    sla_map = get_sla_map(conn)
    ticket = _enrich_ticket(row, sla_map)
    _check_ticket_access(user, ticket)

    history_rows = conn.execute(
        """
        SELECT h.*, u.name AS changed_by_name, u.role AS changed_by_role
        FROM ticket_history h
        JOIN users u ON h.changed_by = u.user_id
        WHERE h.ticket_id = ?
        ORDER BY h.history_id ASC
        """,
        (ticket_id,),
    ).fetchall()
    attachment_rows = conn.execute(
        "SELECT * FROM attachments WHERE ticket_id = ? ORDER BY attachment_id ASC",
        (ticket_id,),
    ).fetchall()
    resolution_row = conn.execute(
        """
        SELECT res.*, u.name AS technician_name
        FROM resolutions res
        JOIN users u ON res.technician_id = u.user_id
        WHERE res.ticket_id = ?
        ORDER BY res.resolution_id DESC
        LIMIT 1
        """,
        (ticket_id,),
    ).fetchone()

    ticket["history"] = [dict(h) for h in history_rows]
    ticket["attachments"] = [dict(a) for a in attachment_rows]
    ticket["resolution"] = dict(resolution_row) if resolution_row else None
    return ticket


def assign_ticket(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    ticket_id: str,
    technician_id: Any,
    note: str | None = None,
) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can assign tickets")

    ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    if not ticket:
        raise ServiceError(404, f"Ticket '{ticket_id}' not found")

    try:
        tech_id = int(technician_id)
    except (TypeError, ValueError):
        raise ServiceError(400, "Valid technician_id is required")

    tech = conn.execute(
        "SELECT user_id, name, role, approved, is_active FROM users WHERE user_id = ?",
        (tech_id,),
    ).fetchone()
    if not tech or tech["role"] != "technician":
        raise ServiceError(400, "Target user must be a technician")
    if tech["approved"] != 1 or tech["is_active"] != 1:
        raise ServiceError(400, "Target technician must be approved and active")

    now_iso = utc_now_iso()
    history_note = (note or "").strip() or f"Assigned to {tech['name']}"

    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            UPDATE tickets
            SET technician_id = ?, assigned_by = ?, assigned_at = ?, status = 'Assigned', updated_at = ?
            WHERE ticket_id = ? AND status = 'Open'
            """,
            (tech_id, user["user_id"], now_iso, now_iso, ticket_id),
        )
        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            raise ServiceError(409, "Ticket cannot be assigned because it is no longer Open")

        conn.execute(
            """
            INSERT INTO ticket_history (ticket_id, changed_by, old_status, new_status, note, changed_at)
            VALUES (?, ?, 'Open', 'Assigned', ?, ?)
            """,
            (ticket_id, user["user_id"], history_note, now_iso),
        )
        _notify(conn, tech_id, ticket_id, "ticket_assigned", f"You have been assigned ticket {ticket_id}: {ticket['title']}", now_iso)
        _notify(conn, ticket["reporter_id"], ticket_id, "ticket_assigned", f"Ticket {ticket_id} was assigned to {tech['name']}.", now_iso)
        _audit(conn, user["user_id"], "assign_ticket", "ticket", ticket_id, f"Assigned to {tech['name']} (#{tech_id})", now_iso)
        conn.execute("COMMIT")
    except ServiceError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    return get_ticket_detail(conn, user, ticket_id)


def reassign_ticket(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    ticket_id: str,
    technician_id: Any,
    note: str | None = None,
) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can reassign tickets")

    ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    if not ticket:
        raise ServiceError(404, f"Ticket '{ticket_id}' not found")
    if ticket["status"] not in ("Assigned", "In Progress"):
        raise ServiceError(400, "Only Assigned or In Progress tickets can be reassigned")

    try:
        tech_id = int(technician_id)
    except (TypeError, ValueError):
        raise ServiceError(400, "Valid technician_id is required")

    tech = conn.execute(
        "SELECT user_id, name, role, approved, is_active FROM users WHERE user_id = ?",
        (tech_id,),
    ).fetchone()
    if not tech or tech["role"] != "technician" or tech["approved"] != 1 or tech["is_active"] != 1:
        raise ServiceError(400, "Target user must be an approved, active technician")

    now_iso = utc_now_iso()
    history_note = (note or "").strip() or f"Reassigned to {tech['name']}"

    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            UPDATE tickets
            SET technician_id = ?, assigned_by = ?, assigned_at = ?, status = 'Assigned', updated_at = ?
            WHERE ticket_id = ? AND status IN ('Assigned', 'In Progress')
            """,
            (tech_id, user["user_id"], now_iso, now_iso, ticket_id),
        )
        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            raise ServiceError(409, "Ticket status changed concurrently")

        conn.execute(
            """
            INSERT INTO ticket_history (ticket_id, changed_by, old_status, new_status, note, changed_at)
            VALUES (?, ?, ?, 'Assigned', ?, ?)
            """,
            (ticket_id, user["user_id"], ticket["status"], history_note, now_iso),
        )
        _notify(conn, tech_id, ticket_id, "ticket_reassigned", f"Ticket {ticket_id} was reassigned to you.", now_iso)
        _notify(conn, ticket["reporter_id"], ticket_id, "ticket_reassigned", f"Ticket {ticket_id} was reassigned to {tech['name']}.", now_iso)
        _audit(conn, user["user_id"], "reassign_ticket", "ticket", ticket_id, f"Reassigned to {tech['name']} (#{tech_id})", now_iso)
        conn.execute("COMMIT")
    except ServiceError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    return get_ticket_detail(conn, user, ticket_id)


def transition_ticket_status(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    ticket_id: str,
    new_status: str,
    note: str | None = None,
) -> dict[str, Any]:
    if new_status not in STATUSES:
        raise ServiceError(400, f"Invalid status. Must be one of: {', '.join(STATUSES)}")

    ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    if not ticket:
        raise ServiceError(404, f"Ticket '{ticket_id}' not found")

    old_status = ticket["status"]
    rule = TRANSITIONS.get((old_status, new_status))
    if not rule:
        raise ServiceError(400, f"Invalid status transition from '{old_status}' to '{new_status}'")

    if user["role"] not in rule["roles"]:
        raise ServiceError(403, f"Role '{user['role']}' is not allowed to transition from '{old_status}' to '{new_status}'")

    if rule.get("require_owner") and user["role"] == "reporter":
        if ticket["reporter_id"] != user["user_id"]:
            raise ServiceError(403, "Only the ticket reporter can cancel this complaint")

    if rule["require_assigned_tech"] and user["role"] == "technician":
        if ticket["technician_id"] != user["user_id"]:
            raise ServiceError(403, "Only the assigned technician can update this ticket")

    clean_note = (note or "").strip()
    if rule["require_note"] and not clean_note:
        raise ServiceError(400, f"A note/reason is required when transitioning to '{new_status}'")

    now_iso = utc_now_iso()
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        if new_status == "Rejected":
            cur = conn.execute(
                """
                UPDATE tickets
                SET status = 'Rejected', technician_id = NULL, rejected_reason = ?, updated_at = ?
                WHERE ticket_id = ? AND status = ?
                """,
                (clean_note, now_iso, ticket_id, old_status),
            )
        elif new_status == "Cancelled":
            cur = conn.execute(
                """
                UPDATE tickets
                SET status = 'Cancelled', technician_id = NULL, cancelled_reason = ?, updated_at = ?
                WHERE ticket_id = ? AND status = ?
                """,
                (clean_note or "Cancelled by reporter", now_iso, ticket_id, old_status),
            )
        elif rule["clear_technician"]:
            cur = conn.execute(
                """
                UPDATE tickets
                SET status = ?, technician_id = NULL, updated_at = ?
                WHERE ticket_id = ? AND status = ?
                """,
                (new_status, now_iso, ticket_id, old_status),
            )
        elif rule["resolve"]:
            cur = conn.execute(
                """
                UPDATE tickets
                SET status = ?, updated_at = ?, resolved_at = ?
                WHERE ticket_id = ? AND status = ?
                """,
                (new_status, now_iso, now_iso, ticket_id, old_status),
            )
        else:
            cur = conn.execute(
                """
                UPDATE tickets
                SET status = ?, updated_at = ?
                WHERE ticket_id = ? AND status = ?
                """,
                (new_status, now_iso, ticket_id, old_status),
            )

        if cur.rowcount == 0:
            conn.execute("ROLLBACK")
            raise ServiceError(409, "Ticket status changed concurrently; please refresh and retry")

        if rule["resolve"]:
            tech_id = ticket["technician_id"] or user["user_id"]
            conn.execute(
                """
                INSERT INTO resolutions (ticket_id, technician_id, resolution_note, resolved_at)
                VALUES (?, ?, ?, ?)
                """,
                (ticket_id, tech_id, clean_note, now_iso),
            )

        history_note = clean_note or f"Status changed to {new_status}"
        conn.execute(
            """
            INSERT INTO ticket_history (ticket_id, changed_by, old_status, new_status, note, changed_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ticket_id, user["user_id"], old_status, new_status, history_note, now_iso),
        )

        # Notifications
        if new_status == "In Progress":
            _notify(conn, ticket["reporter_id"], ticket_id, "work_started", f"Work started on ticket {ticket_id}.", now_iso)
            _notify_admins(conn, ticket_id, "work_started", f"Technician started work on ticket {ticket_id}.", now_iso)
        elif new_status == "Resolved":
            _notify(conn, ticket["reporter_id"], ticket_id, "ticket_resolved", f"Ticket {ticket_id} has been resolved: {clean_note}", now_iso)
            _notify_admins(conn, ticket_id, "ticket_resolved", f"Ticket {ticket_id} was marked Resolved.", now_iso)
        elif new_status == "Rejected":
            _notify(conn, ticket["reporter_id"], ticket_id, "ticket_rejected", f"Ticket {ticket_id} was rejected: {clean_note}", now_iso)
            _audit(conn, user["user_id"], "reject_ticket", "ticket", ticket_id, clean_note, now_iso)
        elif new_status == "Open" and old_status in ("Assigned", "In Progress"):
            _audit(conn, user["user_id"], "return_to_open", "ticket", ticket_id, clean_note, now_iso)

        conn.execute("COMMIT")
    except ServiceError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    return get_ticket_detail(conn, user, ticket_id)


def add_ticket_note(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    ticket_id: str,
    note: str | None,
) -> dict[str, Any]:
    ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    if not ticket:
        raise ServiceError(404, f"Ticket '{ticket_id}' not found")

    if user["role"] == "technician":
        if ticket["technician_id"] != user["user_id"]:
            raise ServiceError(403, "Only the assigned technician can add progress notes")
    elif user["role"] != "admin":
        raise ServiceError(403, "Only the assigned technician or an admin can add progress notes")

    clean_note = (note or "").strip()
    if not clean_note:
        raise ServiceError(400, "Note is required")

    now_iso = utc_now_iso()
    current_status = ticket["status"]
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE tickets SET updated_at = ? WHERE ticket_id = ?", (now_iso, ticket_id))
        conn.execute(
            """
            INSERT INTO ticket_history (ticket_id, changed_by, old_status, new_status, note, changed_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (ticket_id, user["user_id"], current_status, current_status, clean_note, now_iso),
        )
        _notify(
            conn,
            ticket["reporter_id"],
            ticket_id,
            "progress_note",
            f"Update on {ticket_id}: {clean_note}",
            now_iso,
        )
        _notify_admins(
            conn,
            ticket_id,
            "progress_note",
            f"Progress note on {ticket_id}: {clean_note}",
            now_iso,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    return get_ticket_detail(conn, user, ticket_id)


def _valid_image_magic(content: bytes, ext: str) -> bool:
    if ext in (".jpg", ".jpeg"):
        return content.startswith(b"\xff\xd8\xff")
    if ext == ".png":
        return content.startswith(b"\x89PNG\r\n\x1a\n")
    if ext == ".webp":
        return len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    return False


def add_attachment(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    ticket_id: str,
    original_filename: str,
    content_type: str | None,
    content: bytes,
    upload_dir: str,
) -> dict[str, Any]:
    ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
    if not ticket:
        raise ServiceError(404, f"Ticket '{ticket_id}' not found")
    _check_ticket_access(user, ticket)

    ext = os.path.splitext(original_filename or "")[1].lower()
    if ext not in ALLOWED_ATTACHMENT_EXTS:
        raise ServiceError(400, "Invalid file type. Allowed: jpg, jpeg, png, webp")

    mime = (content_type or "").lower()
    if mime not in ALLOWED_ATTACHMENT_MIMES:
        raise ServiceError(400, "Invalid MIME type. Allowed: image/jpeg, image/png, image/webp")

    if len(content) == 0:
        raise ServiceError(400, "Uploaded file is empty")
    if len(content) > MAX_ATTACHMENT_BYTES:
        raise ServiceError(400, "File exceeds maximum allowed size of 3MB")

    if not _valid_image_magic(content, ext):
        raise ServiceError(400, "File content does not match an allowed image format")

    os.makedirs(upload_dir, exist_ok=True)
    safe_name = f"{uuid.uuid4().hex}{ext}"
    file_path = os.path.join(upload_dir, safe_name)
    with open(file_path, "wb") as f:
        f.write(content)

    now_iso = utc_now_iso()
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            INSERT INTO attachments (ticket_id, file_name, file_type, file_path, uploaded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (ticket_id, safe_name, mime, file_path, now_iso),
        )
        attachment_id = cur.lastrowid
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        if os.path.isfile(file_path):
            os.remove(file_path)
        raise
    finally:
        conn.isolation_level = prev_isolation

    row = conn.execute("SELECT * FROM attachments WHERE attachment_id = ?", (attachment_id,)).fetchone()
    return dict(row)


def get_attachment_for_download(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    filename: str,
    upload_dir: str,
) -> dict[str, Any]:
    safe_basename = os.path.basename(filename)
    if safe_basename != filename or not safe_basename:
        raise ServiceError(404, "Attachment not found")

    row = conn.execute("SELECT * FROM attachments WHERE file_name = ?", (safe_basename,)).fetchone()
    if not row:
        raise ServiceError(404, "Attachment not found")

    ticket = conn.execute("SELECT * FROM tickets WHERE ticket_id = ?", (row["ticket_id"],)).fetchone()
    if not ticket:
        raise ServiceError(404, "Ticket not found")

    _check_ticket_access(user, ticket)

    disk_path = os.path.join(upload_dir, safe_basename)
    if not os.path.isfile(disk_path):
        raise ServiceError(404, "Attachment file missing on server")

    return {"file_path": disk_path, "file_type": row["file_type"], "file_name": safe_basename}


def get_dashboard_metrics(conn: sqlite3.Connection, user: dict[str, Any]) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can view dashboard metrics")

    rows = conn.execute("SELECT * FROM tickets").fetchall()
    now = datetime.now(timezone.utc)
    sla_map = get_sla_map(conn)

    open_status_count = 0
    assigned_status_count = 0
    in_progress_status_count = 0
    resolved_count = 0
    rejected_count = 0
    cancelled_count = 0
    overdue_count = 0
    resolution_durations: list[float] = []
    by_category: dict[str, int] = {}
    by_department: dict[str, int] = {}
    by_priority: dict[str, int] = {}

    sla_met_count = 0
    for row in rows:
        t = dict(row)
        by_category[t["category"]] = by_category.get(t["category"], 0) + 1
        by_department[t["department"]] = by_department.get(t["department"], 0) + 1
        by_priority[t["priority"]] = by_priority.get(t["priority"], 0) + 1

        st = t["status"]
        if st == "Open":
            open_status_count += 1
        elif st == "Assigned":
            assigned_status_count += 1
        elif st == "In Progress":
            in_progress_status_count += 1
        elif st == "Resolved":
            resolved_count += 1
            if t["resolved_at"]:
                hrs = (_parse_iso(t["resolved_at"]) - _parse_iso(t["created_at"])).total_seconds() / 3600.0
                resolution_durations.append(hrs)
                due_str = t.get("sla_due_at")
                if due_str and _parse_iso(t["resolved_at"]) <= _parse_iso(due_str):
                    sla_met_count += 1
                elif not due_str and hrs <= sla_map.get(t["priority"], 24.0):
                    sla_met_count += 1
        elif st == "Rejected":
            rejected_count += 1
        elif st == "Cancelled":
            cancelled_count += 1

        if st in ACTIVE_STATUSES and is_overdue(t, now=now, sla_map=sla_map):
            overdue_count += 1

    pending_count = open_status_count + assigned_status_count + in_progress_status_count
    avg_resolution_hours = (
        round(sum(resolution_durations) / len(resolution_durations), 2)
        if resolution_durations
        else None
    )

    sla_compliance_pct = (
        round((sla_met_count / resolved_count) * 100.0, 1)
        if resolved_count > 0
        else None
    )

    return {
        "total_count": len(rows),
        "pending_count": pending_count,
        "solved_count": resolved_count,
        "open_count": pending_count,  # kept for compatibility (status != Resolved active)
        "open_status_count": open_status_count,
        "assigned_count": assigned_status_count,
        "in_progress_count": in_progress_status_count,
        "resolved_count": resolved_count,
        "rejected_count": rejected_count,
        "cancelled_count": cancelled_count,
        "unassigned_count": open_status_count,
        "overdue_count": overdue_count,
        "avg_resolution_hours": avg_resolution_hours,
        "sla_compliance_pct": sla_compliance_pct,
        "by_category": by_category,
        "by_department": by_department,
        "by_priority": by_priority,
    }


def get_technician_performance(conn: sqlite3.Connection, user: dict[str, Any]) -> list[dict[str, Any]]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can view technician performance")

    techs = conn.execute(
        """
        SELECT user_id, name, username, email, department
        FROM users
        WHERE role = 'technician' AND approved = 1
        ORDER BY name ASC
        """
    ).fetchall()

    now = datetime.now(timezone.utc)
    sla_map = get_sla_map(conn)
    result = []
    for tech in techs:
        t_rows = conn.execute(
            "SELECT * FROM tickets WHERE technician_id = ? ORDER BY created_at DESC",
            (tech["user_id"],),
        ).fetchall()

        assigned_count = 0
        in_progress_count = 0
        solved_count = 0
        durations: list[float] = []
        current_tickets = []

        for row in t_rows:
            t = _enrich_ticket(row, sla_map, now=now)
            if t["status"] == "Assigned":
                assigned_count += 1
                current_tickets.append(t)
            elif t["status"] == "In Progress":
                in_progress_count += 1
                current_tickets.append(t)
            elif t["status"] == "Resolved":
                solved_count += 1
                if t["resolved_at"]:
                    hrs = (_parse_iso(t["resolved_at"]) - _parse_iso(t["created_at"])).total_seconds() / 3600.0
                    durations.append(hrs)

        total_assigned = assigned_count + in_progress_count + solved_count
        solved_pct = round((solved_count / total_assigned) * 100.0, 1) if total_assigned > 0 else 0.0
        avg_hrs = round(sum(durations) / len(durations), 2) if durations else None

        result.append({
            "user_id": tech["user_id"],
            "name": tech["name"],
            "username": tech["username"],
            "email": tech["email"],
            "department": tech["department"],
            "assigned_count": assigned_count,
            "in_progress_count": in_progress_count,
            "solved_count": solved_count,
            "solved_pct": solved_pct,
            "avg_resolution_hours": avg_hrs,
            "current_tickets": current_tickets,
        })

    return result


def list_technicians(conn: sqlite3.Connection, user: dict[str, Any]) -> list[dict[str, Any]]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can view technicians")

    rows = conn.execute(
        """
        SELECT u.user_id, u.name, u.username, u.email, u.department, u.is_active,
               SUM(CASE WHEN t.status = 'Assigned' THEN 1 ELSE 0 END) AS assigned_count,
               SUM(CASE WHEN t.status = 'In Progress' THEN 1 ELSE 0 END) AS in_progress_count,
               SUM(CASE WHEN t.status IN ('Assigned', 'In Progress') THEN 1 ELSE 0 END) AS active_count
        FROM users u
        LEFT JOIN tickets t ON u.user_id = t.technician_id
        WHERE u.role = 'technician' AND u.approved = 1 AND u.is_active = 1
        GROUP BY u.user_id, u.name, u.username, u.email, u.department, u.is_active
        ORDER BY active_count ASC, u.name ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def list_users(conn: sqlite3.Connection, user: dict[str, Any]) -> list[dict[str, Any]]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can view users")
    rows = conn.execute(
        "SELECT user_id, name, email, username, role, department, approved, is_active, created_at FROM users ORDER BY user_id ASC"
    ).fetchall()
    return [dict(r) for r in rows]


def list_pending_technicians(conn: sqlite3.Connection, user: dict[str, Any]) -> list[dict[str, Any]]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can view pending technicians")
    rows = conn.execute(
        """
        SELECT user_id, name, email, username, role, department, approved, is_active, created_at
        FROM users
        WHERE role = 'technician' AND approved = 0
        ORDER BY user_id ASC
        """
    ).fetchall()
    return [dict(r) for r in rows]


def approve_user(conn: sqlite3.Connection, user: dict[str, Any], target_user_id: int) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can approve users")

    row = conn.execute(
        "SELECT user_id, name, email, username, role, department, approved, is_active FROM users WHERE user_id = ?",
        (target_user_id,),
    ).fetchone()
    if not row:
        raise ServiceError(404, "User not found")

    now_iso = utc_now_iso()
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE users SET approved = 1, is_active = 1 WHERE user_id = ?", (target_user_id,))
        _notify(conn, target_user_id, None, "account_approved", "Your technician account has been approved by an administrator.", now_iso)
        _audit(conn, user["user_id"], "approve_technician", "user", str(target_user_id), f"Approved {row['name']}", now_iso)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    updated = dict(row)
    updated["approved"] = 1
    updated["is_active"] = 1
    return updated


def reject_user(conn: sqlite3.Connection, user: dict[str, Any], target_user_id: int) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can reject users")

    row = conn.execute(
        "SELECT user_id, name, email, username, role, department, approved FROM users WHERE user_id = ?",
        (target_user_id,),
    ).fetchone()
    if not row:
        raise ServiceError(404, "User not found")
    if row["approved"] == 1:
        raise ServiceError(400, "Cannot reject an already approved user")

    now_iso = utc_now_iso()
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM notifications WHERE user_id = ?", (target_user_id,))
        conn.execute("DELETE FROM sessions WHERE user_id = ?", (target_user_id,))
        conn.execute("DELETE FROM users WHERE user_id = ?", (target_user_id,))
        _audit(conn, user["user_id"], "reject_technician", "user", str(target_user_id), f"Rejected {row['name']}", now_iso)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    return {"message": "Technician request rejected", "user_id": target_user_id}


def set_user_active(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    target_user_id: int,
    active: bool,
) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can activate or deactivate users")
    if target_user_id == user["user_id"] and not active:
        raise ServiceError(400, "You cannot deactivate your own account")

    row = conn.execute(
        "SELECT user_id, name, email, username, role, department, approved, is_active FROM users WHERE user_id = ?",
        (target_user_id,),
    ).fetchone()
    if not row:
        raise ServiceError(404, "User not found")

    now_iso = utc_now_iso()
    flag = 1 if active else 0
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE users SET is_active = ? WHERE user_id = ?", (flag, target_user_id))
        if not active:
            conn.execute("DELETE FROM sessions WHERE user_id = ?", (target_user_id,))
        _audit(
            conn,
            user["user_id"],
            "activate_user" if active else "deactivate_user",
            "user",
            str(target_user_id),
            f"{'Activated' if active else 'Deactivated'} {row['name']}",
            now_iso,
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    updated = dict(row)
    updated["is_active"] = flag
    return updated


def update_profile(conn: sqlite3.Connection, user: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    name = (payload.get("name") or user["name"]).strip()
    department = (payload.get("department") or user["department"]).strip()
    year = (payload.get("year") if payload.get("year") is not None else user.get("year", "")).strip()
    if not name:
        raise ServiceError(400, "Name cannot be empty")
    if not department:
        raise ServiceError(400, "Department cannot be empty")

    # Never allow role, approved, or is_active self-escalation
    conn.execute(
        "UPDATE users SET name = ?, department = ?, year = ? WHERE user_id = ?",
        (name, department, year if user["role"] == "reporter" else user.get("year", ""), user["user_id"]),
    )
    conn.commit()
    row = conn.execute(
        "SELECT user_id, name, email, username, role, department, year, approved, is_active FROM users WHERE user_id = ?",
        (user["user_id"],),
    ).fetchone()
    return dict(row)


def change_password(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    current_password: str,
    new_password: str,
    confirm_password: str,
) -> dict[str, Any]:
    if not current_password or not new_password:
        raise ServiceError(400, "Current and new passwords are required")
    if len(new_password) < 6:
        raise ServiceError(400, "New password must be at least 6 characters")
    if new_password != confirm_password:
        raise ServiceError(400, "New passwords do not match")

    row = conn.execute("SELECT password_hash FROM users WHERE user_id = ?", (user["user_id"],)).fetchone()
    if not row or not verify_password(current_password, row["password_hash"]):
        raise ServiceError(401, "Current password is incorrect")

    now_iso = utc_now_iso()
    conn.execute("UPDATE users SET password_hash = ? WHERE user_id = ?", (hash_password(new_password), user["user_id"]))
    _audit(conn, user["user_id"], "change_password", "user", str(user["user_id"]), "User changed password", now_iso)
    conn.commit()
    return {"message": "Password updated successfully"}


def admin_update_user(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    target_user_id: int,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can edit users")
    row = conn.execute("SELECT * FROM users WHERE user_id = ?", (target_user_id,)).fetchone()
    if not row:
        raise ServiceError(404, "User not found")

    name = (payload.get("name") or row["name"]).strip()
    department = (payload.get("department") or row["department"]).strip()
    email = (payload.get("email") or row["email"]).strip().lower()
    if not name or not department or "@" not in email:
        raise ServiceError(400, "Valid name, email, and department are required")

    now_iso = utc_now_iso()
    try:
        conn.execute(
            "UPDATE users SET name = ?, email = ?, department = ? WHERE user_id = ?",
            (name, email, department, target_user_id),
        )
        _audit(conn, user["user_id"], "update_user", "user", str(target_user_id), f"Updated {name} ({department})", now_iso)
        conn.commit()
    except sqlite3.IntegrityError:
        raise ServiceError(409, "Email already in use")
    updated = conn.execute(
        "SELECT user_id, name, email, username, role, department, approved, is_active, year FROM users WHERE user_id = ?",
        (target_user_id,),
    ).fetchone()
    return dict(updated)


def admin_reset_password(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    target_user_id: int,
    new_password: str,
) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can reset user passwords")
    if not new_password or len(new_password) < 6:
        raise ServiceError(400, "New password must be at least 6 characters")
    row = conn.execute("SELECT user_id, name FROM users WHERE user_id = ?", (target_user_id,)).fetchone()
    if not row:
        raise ServiceError(404, "User not found")

    now_iso = utc_now_iso()
    conn.execute("UPDATE users SET password_hash = ? WHERE user_id = ?", (hash_password(new_password), target_user_id))
    conn.execute("DELETE FROM sessions WHERE user_id = ?", (target_user_id,))
    _audit(conn, user["user_id"], "reset_password", "user", str(target_user_id), f"Reset password for {row['name']}", now_iso)
    conn.commit()
    return {"message": f"Password reset for {row['name']}"}


def create_user_by_admin(conn: sqlite3.Connection, user: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can create users")

    name = (payload.get("name") or "").strip()
    email = (payload.get("email") or "").strip().lower()
    username = (payload.get("username") or "").strip()
    password = payload.get("password") or ""
    role = (payload.get("role") or "technician").strip().lower()
    department = (payload.get("department") or "").strip() or "IT Support"

    if not name:
        raise ServiceError(400, "Name is required")
    if not email or "@" not in email:
        raise ServiceError(400, "A valid email is required")
    if len(username) < 3:
        raise ServiceError(400, "Username must be at least 3 characters")
    if len(password) < 6:
        raise ServiceError(400, "Password must be at least 6 characters")
    if role not in ("reporter", "technician", "admin"):
        raise ServiceError(400, "Invalid role")

    pw_hash = hash_password(password)
    now_iso = utc_now_iso()
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        dup = conn.execute(
            "SELECT user_id FROM users WHERE LOWER(email) = ? OR LOWER(username) = ?",
            (email, username.lower()),
        ).fetchone()
        if dup:
            conn.execute("ROLLBACK")
            raise ServiceError(409, "Email or username already exists")

        cur = conn.execute(
            """
            INSERT INTO users (name, email, username, password_hash, role, department, approved, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 1, 1, ?)
            """,
            (name, email, username, pw_hash, role, department, now_iso),
        )
        new_id = cur.lastrowid
        _audit(conn, user["user_id"], "create_user", "user", str(new_id), f"Created {role} {name}", now_iso)
        conn.execute("COMMIT")
    except ServiceError:
        raise
    except Exception:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = prev_isolation

    return {
        "user_id": new_id,
        "name": name,
        "email": email,
        "username": username,
        "role": role,
        "department": department,
        "approved": 1,
        "is_active": 1,
    }


def list_notifications(conn: sqlite3.Connection, user: dict[str, Any]) -> dict[str, Any]:
    rows = conn.execute(
        """
        SELECT * FROM notifications
        WHERE user_id = ?
        ORDER BY notification_id DESC
        LIMIT 50
        """,
        (user["user_id"],),
    ).fetchall()
    items = [dict(r) for r in rows]
    unread_count = sum(1 for n in items if n["is_read"] == 0)
    return {"unread_count": unread_count, "notifications": items}


def mark_notification_read(conn: sqlite3.Connection, user: dict[str, Any], notification_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM notifications WHERE notification_id = ?", (notification_id,)).fetchone()
    if not row:
        raise ServiceError(404, "Notification not found")
    if row["user_id"] != user["user_id"]:
        raise ServiceError(403, "Cannot modify another user's notification")
    conn.execute("UPDATE notifications SET is_read = 1 WHERE notification_id = ?", (notification_id,))
    conn.commit()
    return {"notification_id": notification_id, "is_read": 1}


def mark_all_notifications_read(conn: sqlite3.Connection, user: dict[str, Any]) -> dict[str, Any]:
    conn.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ? AND is_read = 0", (user["user_id"],))
    conn.commit()
    return {"message": "All notifications marked as read"}


def list_categories(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM categories ORDER BY category_id ASC").fetchall()
    return [dict(r) for r in rows]


def create_category(conn: sqlite3.Connection, user: dict[str, Any], name: str, description: str = "") -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can manage categories")
    clean = (name or "").strip()
    if not clean:
        raise ServiceError(400, "Category name is required")
    now_iso = utc_now_iso()
    try:
        cur = conn.execute(
            "INSERT INTO categories (name, description, is_active, created_at) VALUES (?, ?, 1, ?)",
            (clean, (description or "").strip(), now_iso),
        )
        _audit(conn, user["user_id"], "create_category", "category", str(cur.lastrowid), clean, now_iso)
        conn.commit()
    except sqlite3.IntegrityError:
        raise ServiceError(409, "Category already exists")
    return dict(conn.execute("SELECT * FROM categories WHERE category_id = ?", (cur.lastrowid,)).fetchone())


def list_departments(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM departments ORDER BY name ASC").fetchall()]


def create_department(conn: sqlite3.Connection, user: dict[str, Any], name: str, code: str = "") -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can manage departments")
    clean = (name or "").strip()
    if not clean:
        raise ServiceError(400, "Department name is required")
    now_iso = utc_now_iso()
    try:
        cur = conn.execute(
            "INSERT INTO departments (name, code, created_at) VALUES (?, ?, ?)",
            (clean, (code or "").strip(), now_iso),
        )
        _audit(conn, user["user_id"], "create_department", "department", str(cur.lastrowid), clean, now_iso)
        conn.commit()
    except sqlite3.IntegrityError:
        raise ServiceError(409, "Department already exists")
    return dict(conn.execute("SELECT * FROM departments WHERE department_id = ?", (cur.lastrowid,)).fetchone())


def list_locations(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM locations ORDER BY label ASC").fetchall()]


def create_location(conn: sqlite3.Connection, user: dict[str, Any], department: str, building: str, room: str) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can manage locations")
    d = (department or "").strip()
    b = (building or "").strip()
    r = (room or "").strip()
    if not d or not b or not r:
        raise ServiceError(400, "Department, building, and room are required")
    label = f"{b} - {r}"
    now_iso = utc_now_iso()
    try:
        cur = conn.execute(
            "INSERT INTO locations (department, building, room, label, created_at) VALUES (?, ?, ?, ?, ?)",
            (d, b, r, label, now_iso),
        )
        _audit(conn, user["user_id"], "create_location", "location", str(cur.lastrowid), label, now_iso)
        conn.commit()
    except sqlite3.IntegrityError:
        raise ServiceError(409, "Location already exists")
    return dict(conn.execute("SELECT * FROM locations WHERE location_id = ?", (cur.lastrowid,)).fetchone())


def list_sla(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM sla_config ORDER BY target_hours ASC").fetchall()]


def update_sla(conn: sqlite3.Connection, user: dict[str, Any], priority: str, target_hours: float) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can update SLA targets")
    if priority not in PRIORITIES:
        raise ServiceError(400, "Invalid priority")
    if target_hours <= 0:
        raise ServiceError(400, "Target hours must be positive")
    now_iso = utc_now_iso()
    conn.execute(
        "UPDATE sla_config SET target_hours = ?, updated_at = ? WHERE priority = ?",
        (float(target_hours), now_iso, priority),
    )
    _audit(conn, user["user_id"], "update_sla", "sla", priority, f"Set {priority} SLA to {target_hours}h", now_iso)
    conn.commit()
    return dict(conn.execute("SELECT * FROM sla_config WHERE priority = ?", (priority,)).fetchone())


def list_audit_logs(conn: sqlite3.Connection, user: dict[str, Any]) -> list[dict[str, Any]]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can view audit logs")
    rows = conn.execute(
        """
        SELECT a.*, u.name AS actor_name, u.role AS actor_role
        FROM audit_logs a
        JOIN users u ON a.actor_id = u.user_id
        ORDER BY a.audit_id DESC
        LIMIT 100
        """
    ).fetchall()
    return [dict(r) for r in rows]


def get_reports_summary(conn: sqlite3.Connection, user: dict[str, Any]) -> dict[str, Any]:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can view reports")

    metrics = get_dashboard_metrics(conn, user)
    daily_rows = conn.execute(
        """
        SELECT substr(created_at, 1, 10) AS day, COUNT(*) AS count
        FROM tickets
        GROUP BY substr(created_at, 1, 10)
        ORDER BY day ASC
        """
    ).fetchall()
    return {
        "metrics": metrics,
        "tickets_over_time": [dict(r) for r in daily_rows],
        "technician_performance": get_technician_performance(conn, user),
    }


def export_tickets_csv(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    status: str | None = None,
    priority: str | None = None,
    category: str | None = None,
    department: str | None = None,
) -> str:
    if user["role"] != "admin":
        raise ServiceError(403, "Only admins can export CSV reports")
    tickets = list_tickets(
        conn,
        user,
        status=status,
        priority=priority,
        category=category,
        department=department,
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "ticket_id", "title", "category", "priority", "status",
        "department", "location", "reporter_name", "technician_name",
        "overdue", "created_at", "resolved_at",
    ])
    for t in tickets:
        writer.writerow([
            t["ticket_id"],
            t["title"],
            t["category"],
            t["priority"],
            t["status"],
            t["department"],
            t["location"],
            t.get("reporter_name", ""),
            t.get("technician_name") or "",
            t["overdue"],
            t["created_at"],
            t.get("resolved_at") or "",
        ])
    return buf.getvalue()
