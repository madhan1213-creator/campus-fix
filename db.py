import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

DEFAULT_DB_PATH = "campusfix.db"

DEFAULT_CATEGORIES = [
    ("Electrical", "Power outlets, wiring, switches, lighting"),
    ("Computer / IT", "Desktops, laptops, OS, software licenses"),
    ("Laboratory Equipment", "Lab instruments, oscilloscopes, GPUs, kits"),
    ("Network / Internet", "Wi-Fi, Ethernet ports, switches, routers"),
    ("Plumbing", "Water supply, leaks, restrooms, drainage"),
    ("Furniture", "Desks, chairs, whiteboards, cabinets"),
    ("Classroom Facilities", "Projectors, podiums, AC, audio systems"),
    ("Cleaning / Maintenance", "Janitorial, sanitation, and general upkeep"),
    ("Other", "General campus maintenance requests"),
    # Legacy categories preserved for backward compatibility
    ("Hardware", "Hardware devices and peripherals"),
    ("Software", "Software and licensing issues"),
    ("Network", "Campus network connectivity"),
    ("Facility", "Building and facility maintenance"),
]

DEFAULT_DEPARTMENTS = [
    ("CSE (AI&ML)", "CSE-AIML"),
    ("ECE", "ECE"),
    ("IT Operations", "IT-OPS"),
    ("IT Support", "IT-SUP"),
    ("Facilities", "FAC"),
]

DEFAULT_LOCATIONS = [
    ("CSE (AI&ML)", "Academic Block A", "AI Lab - PC-12", "CSE AI Lab - PC-12"),
    ("CSE (AI&ML)", "Academic Block A", "Systems Lab - PC-04", "CSE Systems Lab - PC-04"),
    ("ECE", "Main Block", "Room 204", "Main Block - Room 204"),
    ("ECE", "ECE Block", "Seminar Hall", "ECE Seminar Hall"),
    ("ECE", "ECE Block", "Design Lab - Bay 2", "ECE Design Lab - Bay 2"),
]

DEFAULT_SLA = [
    ("High", 4.0),
    ("Medium", 24.0),
    ("Low", 72.0),
]


def hash_password(password: str, salt: str | None = None) -> str:
    s = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s.encode("utf-8"), 200_000).hex()
    return f"pbkdf2${s}${dk}"


def verify_password(password: str, stored_hash: str) -> bool:
    if stored_hash.startswith("pbkdf2$"):
        parts = stored_hash.split("$", 2)
        if len(parts) != 3:
            return False
        _, salt, expected = parts
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 200_000).hex()
        return hmac.compare_digest(actual, expected)
    if "$" not in stored_hash:
        return False
    salt, expected = stored_hash.split("$", 1)
    actual = hashlib.sha256((salt + password).encode("utf-8")).hexdigest()
    return hmac.compare_digest(actual, expected)


def normalize_location(location: str) -> str:
    return "".join(ch for ch in location.lower() if ch.isalnum())


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def get_db_path() -> str:
    return os.environ.get("CAMPUSFIX_DB", DEFAULT_DB_PATH)


def get_connection(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    conn = sqlite3.connect(path, check_same_thread=False, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('reporter', 'technician', 'admin')),
    department TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 1,
    is_active INTEGER NOT NULL DEFAULT 1,
    year TEXT NOT NULL DEFAULT '',
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS departments (
    department_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS locations (
    location_id INTEGER PRIMARY KEY AUTOINCREMENT,
    department TEXT NOT NULL,
    building TEXT NOT NULL,
    room TEXT NOT NULL,
    label TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS categories (
    category_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sla_config (
    priority TEXT PRIMARY KEY CHECK(priority IN ('Low', 'Medium', 'High')),
    target_hours REAL NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    category TEXT NOT NULL,
    priority TEXT NOT NULL CHECK(priority IN ('Low', 'Medium', 'High')),
    location TEXT NOT NULL,
    location_norm TEXT NOT NULL,
    building TEXT NOT NULL DEFAULT '',
    floor TEXT NOT NULL DEFAULT '',
    room TEXT NOT NULL DEFAULT '',
    department TEXT NOT NULL,
    reporter_id INTEGER NOT NULL REFERENCES users(user_id),
    technician_id INTEGER REFERENCES users(user_id),
    assigned_by INTEGER REFERENCES users(user_id),
    assigned_at TEXT,
    status TEXT NOT NULL CHECK(status IN ('Open', 'Assigned', 'In Progress', 'Resolved', 'Rejected', 'Cancelled')),
    sla_due_at TEXT,
    rejected_reason TEXT,
    cancelled_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS attachments (
    attachment_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id),
    file_name TEXT NOT NULL,
    file_type TEXT NOT NULL,
    file_path TEXT NOT NULL,
    uploaded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ticket_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id),
    changed_by INTEGER NOT NULL REFERENCES users(user_id),
    old_status TEXT,
    new_status TEXT NOT NULL,
    note TEXT,
    changed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resolutions (
    resolution_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id),
    technician_id INTEGER NOT NULL REFERENCES users(user_id),
    resolution_note TEXT NOT NULL,
    resolved_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    created_at TEXT NOT NULL,
    expires_at TEXT
);

CREATE TABLE IF NOT EXISTS notifications (
    notification_id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(user_id),
    ticket_id TEXT REFERENCES tickets(ticket_id),
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id INTEGER NOT NULL REFERENCES users(user_id),
    action TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tickets_reporter ON tickets(reporter_id);
CREATE INDEX IF NOT EXISTS idx_tickets_technician ON tickets(technician_id);
CREATE INDEX IF NOT EXISTS idx_tickets_status ON tickets(status);
CREATE INDEX IF NOT EXISTS idx_tickets_priority ON tickets(priority);
CREATE INDEX IF NOT EXISTS idx_tickets_location_norm ON tickets(location_norm);
CREATE INDEX IF NOT EXISTS idx_notifications_user_read ON notifications(user_id, is_read);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at);
"""


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def migrate_db(conn: sqlite3.Connection) -> None:
    """Safely migrate existing tables in place without deleting any records."""
    user_cols = _table_columns(conn, "users")
    if "username" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN username TEXT")
        rows = conn.execute("SELECT user_id, email FROM users").fetchall()
        for r in rows:
            base = "".join(ch for ch in r["email"].split("@")[0].lower() if ch.isalnum() or ch in "._-") or f"user{r['user_id']}"
            candidate = base
            if conn.execute("SELECT 1 FROM users WHERE LOWER(username) = ? AND user_id != ?", (candidate, r["user_id"])).fetchone():
                candidate = f"{base}_{r['user_id']}"
            conn.execute("UPDATE users SET username = ? WHERE user_id = ?", (candidate, r["user_id"]))
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_unique ON users(username)")
    if "approved" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN approved INTEGER NOT NULL DEFAULT 1")
    if "is_active" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
    if "year" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN year TEXT NOT NULL DEFAULT ''")
    if "created_at" not in user_cols:
        conn.execute("ALTER TABLE users ADD COLUMN created_at TEXT")
        conn.execute("UPDATE users SET created_at = ? WHERE created_at IS NULL", (utc_now_iso(),))

    session_cols = _table_columns(conn, "sessions")
    if "expires_at" not in session_cols:
        conn.execute("ALTER TABLE sessions ADD COLUMN expires_at TEXT")

    # Check if tickets table needs migration (new columns or relaxed category/status CHECK)
    ticket_sql_row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='tickets'").fetchone()
    ticket_cols = _table_columns(conn, "tickets")
    needs_ticket_rebuild = (
        ticket_sql_row is not None
        and ("'Electrical'" in ticket_sql_row[0] or "CHECK(category IN ('Hardware'" in ticket_sql_row[0] or "'Rejected'" not in ticket_sql_row[0])
    )
    if needs_ticket_rebuild:
        conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF;")
        conn.execute("PRAGMA legacy_alter_table = ON;")
        conn.execute("ALTER TABLE tickets RENAME TO tickets_old")
        conn.execute(
            """
            CREATE TABLE tickets (
                ticket_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                category TEXT NOT NULL,
                priority TEXT NOT NULL CHECK(priority IN ('Low', 'Medium', 'High')),
                location TEXT NOT NULL,
                location_norm TEXT NOT NULL,
                building TEXT NOT NULL DEFAULT '',
                room TEXT NOT NULL DEFAULT '',
                department TEXT NOT NULL,
                reporter_id INTEGER NOT NULL REFERENCES users(user_id),
                technician_id INTEGER REFERENCES users(user_id),
                assigned_by INTEGER REFERENCES users(user_id),
                assigned_at TEXT,
                status TEXT NOT NULL CHECK(status IN ('Open', 'Assigned', 'In Progress', 'Resolved', 'Rejected', 'Cancelled')),
                sla_due_at TEXT,
                rejected_reason TEXT,
                cancelled_reason TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resolved_at TEXT
            )
            """
        )
        conn.execute(
            """
            INSERT INTO tickets (
                ticket_id, title, description, category, priority,
                location, location_norm, department, reporter_id, technician_id,
                status, created_at, updated_at, resolved_at
            )
            SELECT ticket_id, title, description, category, priority,
                   location, location_norm, department, reporter_id, technician_id,
                   status, created_at, updated_at, resolved_at
            FROM tickets_old
            """
        )
        conn.execute("DROP TABLE tickets_old")
        conn.commit()
        conn.execute("PRAGMA legacy_alter_table = OFF;")
        conn.execute("PRAGMA foreign_keys = ON;")
    else:
        for col, ddl in [
            ("building", "ALTER TABLE tickets ADD COLUMN building TEXT NOT NULL DEFAULT ''"),
            ("floor", "ALTER TABLE tickets ADD COLUMN floor TEXT NOT NULL DEFAULT ''"),
            ("room", "ALTER TABLE tickets ADD COLUMN room TEXT NOT NULL DEFAULT ''"),
            ("assigned_by", "ALTER TABLE tickets ADD COLUMN assigned_by INTEGER REFERENCES users(user_id)"),
            ("assigned_at", "ALTER TABLE tickets ADD COLUMN assigned_at TEXT"),
            ("sla_due_at", "ALTER TABLE tickets ADD COLUMN sla_due_at TEXT"),
            ("rejected_reason", "ALTER TABLE tickets ADD COLUMN rejected_reason TEXT"),
            ("cancelled_reason", "ALTER TABLE tickets ADD COLUMN cancelled_reason TEXT"),
        ]:
            if col not in ticket_cols:
                conn.execute(ddl)

    conn.commit()


def ensure_configured_accounts(conn: sqlite3.Connection) -> None:
    """Create initial admin/technician accounts from env vars without overwriting existing ones."""
    now_iso = utc_now_iso()
    admin_username = (os.environ.get("ADMIN_USERNAME") or "campusadmin").strip()
    admin_password = os.environ.get("ADMIN_PASSWORD") or ""
    if admin_password:
        existing_admin = conn.execute(
            "SELECT user_id FROM users WHERE LOWER(username) = ?",
            (admin_username.lower(),),
        ).fetchone()
        if not existing_admin:
            conn.execute(
                """
                INSERT INTO users (name, email, username, password_hash, role, department, approved, is_active, year, created_at)
                VALUES (?, ?, ?, ?, 'admin', 'IT Operations', 1, 1, '', ?)
                """,
                ("Campus Admin", f"{admin_username}@campus.com", admin_username, hash_password(admin_password), now_iso),
            )

    tech_username = (os.environ.get("TECH_USERNAME") or "technician01").strip()
    tech_password = os.environ.get("TECH_PASSWORD") or ""
    if tech_password:
        existing_tech = conn.execute(
            "SELECT user_id FROM users WHERE LOWER(username) = ?",
            (tech_username.lower(),),
        ).fetchone()
        if not existing_tech:
            conn.execute(
                """
                INSERT INTO users (name, email, username, password_hash, role, department, approved, is_active, year, created_at)
                VALUES (?, ?, ?, ?, 'technician', 'IT Support', 1, 1, '', ?)
                """,
                ("Initial Technician", f"{tech_username}@campus.com", tech_username, hash_password(tech_password), now_iso),
            )
    conn.commit()


def init_db(db_path: str | None = None) -> None:
    conn = get_connection(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
        migrate_db(conn)
        seed_reference_data(conn)
        seed_db(conn)
        ensure_configured_accounts(conn)
    finally:
        conn.close()


def seed_reference_data(conn: sqlite3.Connection) -> None:
    now_iso = utc_now_iso()
    for name, desc in DEFAULT_CATEGORIES:
        conn.execute(
            "INSERT OR IGNORE INTO categories (name, description, is_active, created_at) VALUES (?, ?, 1, ?)",
            (name, desc, now_iso),
        )
    for name, code in DEFAULT_DEPARTMENTS:
        conn.execute(
            "INSERT OR IGNORE INTO departments (name, code, created_at) VALUES (?, ?, ?)",
            (name, code, now_iso),
        )
    for dept, building, room, label in DEFAULT_LOCATIONS:
        conn.execute(
            "INSERT OR IGNORE INTO locations (department, building, room, label, created_at) VALUES (?, ?, ?, ?, ?)",
            (dept, building, room, label, now_iso),
        )
    for prio, hrs in DEFAULT_SLA:
        conn.execute(
            "INSERT OR IGNORE INTO sla_config (priority, target_hours, updated_at) VALUES (?, ?, ?)",
            (prio, hrs, now_iso),
        )
    conn.commit()


def seed_db(conn: sqlite3.Connection) -> None:
    existing = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    if existing > 0:
        return

    now_iso = utc_now_iso()
    users = [
        ("Asha Admin", "admin@campus.com", "admin", hash_password("admin123"), "admin", "IT Operations", 1, 1, now_iso),
        ("Ravi Tech", "tech1@campus.com", "tech1", hash_password("tech123"), "technician", "IT Support", 1, 1, now_iso),
        ("Maya Tech", "tech2@campus.com", "tech2", hash_password("tech123"), "technician", "Facilities", 1, 1, now_iso),
        ("Kiran Reporter", "rep1@campus.com", "rep1", hash_password("rep123"), "reporter", "CSE (AI&ML)", 1, 1, now_iso),
        ("Sneha Reporter", "rep2@campus.com", "rep2", hash_password("rep123"), "reporter", "ECE", 1, 1, now_iso),
    ]
    conn.executemany(
        """
        INSERT INTO users (name, email, username, password_hash, role, department, approved, is_active, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        users,
    )

    now = datetime.now(timezone.utc).replace(microsecond=0)
    t1_created = now - timedelta(hours=6)
    t2_created = now - timedelta(hours=2)
    t3_created = now - timedelta(hours=10)
    t4_created = now - timedelta(hours=12)
    t4_resolved = now - timedelta(hours=8)
    t5_created = now - timedelta(hours=30)
    t6_created = now - timedelta(hours=5)
    t6_resolved = now - timedelta(hours=3)

    tickets = [
        (
            "TKT-1",
            "GPU workstation not booting",
            "System powers on with fans spinning but no display output on monitor.",
            "Hardware",
            "High",
            "CSE AI Lab - PC-12",
            normalize_location("CSE AI Lab - PC-12"),
            "Academic Block A",
            "AI Lab - PC-12",
            "CSE (AI&ML)",
            4,
            None,
            None,
            None,
            "Open",
            (t1_created + timedelta(hours=4)).isoformat(),
            t1_created.isoformat(),
            t1_created.isoformat(),
            None,
        ),
        (
            "TKT-2",
            "Wi-Fi drops intermittently in lecture hall",
            "Students lose connection every 15 minutes near the podium.",
            "Network",
            "Medium",
            "Main Block - Room 204",
            normalize_location("Main Block - Room 204"),
            "Main Block",
            "Room 204",
            "ECE",
            5,
            2,
            1,
            t2_created.isoformat(),
            "Assigned",
            (t2_created + timedelta(hours=24)).isoformat(),
            t2_created.isoformat(),
            t2_created.isoformat(),
            None,
        ),
        (
            "TKT-3",
            "Projector lamp flickering",
            "Projector dims and flickers during afternoon classes.",
            "Facility",
            "Low",
            "ECE Seminar Hall",
            normalize_location("ECE Seminar Hall"),
            "ECE Block",
            "Seminar Hall",
            "ECE",
            5,
            3,
            1,
            t3_created.isoformat(),
            "In Progress",
            (t3_created + timedelta(hours=72)).isoformat(),
            t3_created.isoformat(),
            (now - timedelta(hours=1)).isoformat(),
            None,
        ),
        (
            "TKT-4",
            "Python IDE license server timeout",
            "Lab machines fail to reach campus license server.",
            "Software",
            "Medium",
            "CSE Systems Lab - PC-04",
            normalize_location("CSE Systems Lab - PC-04"),
            "Academic Block A",
            "Systems Lab - PC-04",
            "CSE (AI&ML)",
            4,
            2,
            1,
            t4_created.isoformat(),
            "Resolved",
            (t4_created + timedelta(hours=24)).isoformat(),
            t4_created.isoformat(),
            t4_resolved.isoformat(),
            t4_resolved.isoformat(),
        ),
        (
            "TKT-5",
            "AC unit leaking condensation",
            "Water dripping onto rear desks in ECE Design Lab.",
            "Facility",
            "Medium",
            "ECE Design Lab - Bay 2",
            normalize_location("ECE Design Lab - Bay 2"),
            "ECE Block",
            "Design Lab - Bay 2",
            "ECE",
            5,
            None,
            None,
            None,
            "Open",
            (t5_created + timedelta(hours=24)).isoformat(),
            t5_created.isoformat(),
            t5_created.isoformat(),
            None,
        ),
        (
            "TKT-6",
            "Switch port dead at podium",
            "Ethernet wall jack has no link light during lab exam.",
            "Network",
            "High",
            "CSE AI Lab - Podium",
            normalize_location("CSE AI Lab - Podium"),
            "Academic Block A",
            "AI Lab - Podium",
            "CSE (AI&ML)",
            4,
            2,
            1,
            t6_created.isoformat(),
            "Resolved",
            (t6_created + timedelta(hours=4)).isoformat(),
            t6_created.isoformat(),
            t6_resolved.isoformat(),
            t6_resolved.isoformat(),
        ),
    ]
    conn.executemany(
        """
        INSERT INTO tickets (
            ticket_id, title, description, category, priority,
            location, location_norm, building, room, department,
            reporter_id, technician_id, assigned_by, assigned_at,
            status, sla_due_at, created_at, updated_at, resolved_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        tickets,
    )

    history = [
        ("TKT-1", 4, None, "Open", "Ticket created", t1_created.isoformat()),
        ("TKT-2", 5, None, "Open", "Ticket created", t2_created.isoformat()),
        ("TKT-2", 1, "Open", "Assigned", "Assigned to Ravi Tech", t2_created.isoformat()),
        ("TKT-3", 5, None, "Open", "Ticket created", t3_created.isoformat()),
        ("TKT-3", 1, "Open", "Assigned", "Assigned to Maya Tech", t3_created.isoformat()),
        ("TKT-3", 3, "Assigned", "In Progress", "Inspecting projector bulb", (now - timedelta(hours=1)).isoformat()),
        ("TKT-4", 4, None, "Open", "Ticket created", t4_created.isoformat()),
        ("TKT-4", 1, "Open", "Assigned", "Assigned to Ravi Tech", t4_created.isoformat()),
        ("TKT-4", 2, "Assigned", "In Progress", "Checking license daemon", t4_created.isoformat()),
        ("TKT-4", 2, "In Progress", "Resolved", "Restarted license service and verified seats", t4_resolved.isoformat()),
        ("TKT-5", 5, None, "Open", "Ticket created", t5_created.isoformat()),
        ("TKT-6", 4, None, "Open", "Ticket created", t6_created.isoformat()),
        ("TKT-6", 1, "Open", "Assigned", "Assigned to Ravi Tech", t6_created.isoformat()),
        ("TKT-6", 2, "Assigned", "In Progress", "Testing wall jack", t6_created.isoformat()),
        ("TKT-6", 2, "In Progress", "Resolved", "Re-terminated keystone jack and verified 1Gbps link", t6_resolved.isoformat()),
    ]
    conn.executemany(
        """
        INSERT INTO ticket_history (ticket_id, changed_by, old_status, new_status, note, changed_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        history,
    )

    conn.executemany(
        """
        INSERT INTO resolutions (ticket_id, technician_id, resolution_note, resolved_at)
        VALUES (?, ?, ?, ?)
        """,
        [
            ("TKT-4", 2, "Restarted license service and verified seats", t4_resolved.isoformat()),
            ("TKT-6", 2, "Re-terminated keystone jack and verified 1Gbps link", t6_resolved.isoformat()),
        ],
    )

    conn.commit()
