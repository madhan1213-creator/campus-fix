# CampusFix — Smart Campus Issue Management System

CampusFix is a unified, full-stack campus maintenance and laboratory resource issue tracking application built with **FastAPI**, **SQLite (`sqlite3`)**, **ReportLab** (A4 PDF reporting), **Server-Sent Events (SSE)**, and a clean **HTML/CSS/JS** SaaS frontend.

## Features
- **One Common Login (`/`)**: Automatic backend role detection (`reporter` → `/reporter`, `technician` → `/technician`, `admin` → `/admin`), PBKDF2-HMAC-SHA256 password hashing, HTTP-only session cookies, session expiration, and login rate limiting.
- **Student Portal (`/reporter`)**: Self-registration, complaint submission with 9 categories, building/floor/room/location, 3 MB image upload, duplicate location warning, edit/cancel rules, timeline, and live notifications.
- **Technician Portal (`/technician`)**: Admin-managed accounts, unassigned queue, assigned/in-progress/completed views, progress notes, mandatory resolution notes, and **Technician A4 PDF Report** download.
- **Admin Portal (`/admin`)**: Real-time dashboard metrics & charts, SLA compliance tracking (`High 4h / Medium 24h / Low 72h` calendar hours), assign/reassign/reject workflows, technician & student management, catalog/SLA configuration, audit trail, CSV export, and **Campus-wide A4 PDF Reports**.

## Installation
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Environment Configuration
Copy `.env.example` to `.env` and configure your values:
```bash
cp .env.example .env
```

## Database Initialization & Account Setup
The SQLite database (`campusfix.db`) is initialized and safely migrated automatically on startup (`db.init_db()`).
To initialize or update the `campusadmin` and `technician01` accounts securely:
```bash
ADMIN_PASSWORD="YourStrongAdminPassword" TECH_PASSWORD="YourStrongTechPassword" python setup_accounts.py
```

### Database Backup & Recovery
```bash
mkdir -p backups
cp campusfix.db backups/campusfix_backup_$(date +%Y%m%d_%H%M%S).db
```

## Running the Application
```bash
uvicorn app:app --reload
```
Open `http://127.0.0.1:8000` in your browser.

## Running Tests
```bash
pytest -v
```
