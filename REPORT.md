# CampusFix — Production-Ready Smart Campus Issue Tracking System

## 1. What we built
CampusFix is a full-stack campus maintenance and IT issue tracking application with three dedicated portals (`/reporter`, `/technician`, `/admin`), a portal chooser (`/`), a FastAPI backend, SQLite (`sqlite3`, no ORM) with safe in-place migrations, and a clean light-theme SaaS frontend (`static/style.css`, `static/animations.css`, `static/app.js`).

## 2. Roles & Portals
- **Reporter (`/reporter`)**: Registers with instant approval, logs in by email or username, submits complaints across 8 college categories (`Electrical`, `Computer / IT`, `Laboratory Equipment`, `Network / Internet`, `Plumbing`, `Furniture`, `Classroom Facilities`, `Other`), uploads validated photos (max 3 MB), receives live duplicate warnings, edits `Open` complaints, cancels `Open`/`Assigned` complaints, views ticket history/progress/resolution notes, and receives real-time notifications.
- **Technician (`/technician`)**: Registers with pending admin approval (`approved = 0`), logs in only after approval, views assigned work and completed tickets, starts work (`Assigned -> In Progress`), logs progress notes (`POST /tickets/{id}/notes`), and marks tickets `Resolved` with a mandatory resolution note.
- **Admin (`/admin`)**: Registers only with `ADMIN_INVITE_CODE`, monitors 8 live dashboard metrics and 5 charts, assigns and reassigns approved/active technicians, rejects or returns tickets to `Open`, approves/rejects technician requests, creates/activates/deactivates users, configures categories, departments, locations, and SLA targets, exports filtered CSV reports, and reviews the administrative audit trail.

## 3. Data model
- `users(user_id, name, email UNIQUE, username UNIQUE, password_hash, role, department, approved, is_active, created_at)`
- `tickets(ticket_id 'TKT-n', title, description, category, priority, location, location_norm, building, room, department, reporter_id, technician_id, assigned_by, assigned_at, status, sla_due_at, rejected_reason, cancelled_reason, created_at, updated_at, resolved_at)`
- `attachments`, `ticket_history` (append-only), `resolutions`, `sessions`, `notifications`, `audit_logs`, `categories`, `departments`, `locations`, `sla_config`.

## 4. Workflow & SLA
- Statuses: `Open`, `Assigned`, `In Progress`, `Resolved`, `Rejected`, `Cancelled`.
- Configurable SLA targets in `sla_config` (defaults: `High = 4h`, `Medium = 24h`, `Low = 72h`).
- Overdue detection: active tickets (`Open`, `Assigned`, `In Progress`) where current UTC time exceeds `sla_due_at` (`remaining_hours < 0`).

## 5. Environment Variables
| Variable | Default | Description |
|---|---|---|
| `CAMPUSFIX_DB` | `campusfix.db` | Path to SQLite database file |
| `CAMPUSFIX_UPLOAD_DIR` | `uploads` | Directory for uploaded issue photographs |
| `ADMIN_INVITE_CODE` | `CAMPUS-ADMIN-2026` | Invitation code required for admin registration |

## 6. Database Backup & Migration
- Before upgrading an existing database, copy it to `backups/`:
  ```bash
  mkdir -p backups
  cp campusfix.db backups/campusfix_backup_$(date +%Y%m%d_%H%M%S).db
  ```
- On startup, `db.init_db()` runs `migrate_db()` which safely inspects `PRAGMA table_info(...)` and adds missing columns, tables, and indexes without deleting existing user or ticket records.

## 7. How to Run & Test
```bash
pip install -r requirements.txt
uvicorn app:app --reload
```
Open `http://127.0.0.1:8000` in a browser. Run the automated test suite with:
```bash
pytest -v
```

## 8. Verification Results
- Automated suite (`pytest -v`): **27 passed** covering auth, portal isolation, technician approval, reporter edit/cancel, admin assign/reassign/reject/user activation, SLA/catalog management, notifications, audit logs, CSV export, concurrency (`409`), and full 16-step E2E workflow.
- Limitations: Uses local filesystem storage (`uploads/`) and single-node SQLite (`BEGIN IMMEDIATE`); for multi-node horizontal scaling, migrate to PostgreSQL and S3-compatible object storage.
