import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import db
from app import app


@pytest.fixture()
def test_env(tmp_path, monkeypatch):
    db_file = tmp_path / "test_campusfix.db"
    upload_dir = tmp_path / "uploads"
    monkeypatch.setenv("CAMPUSFIX_DB", str(db_file))
    monkeypatch.setenv("CAMPUSFIX_UPLOAD_DIR", str(upload_dir))
    with TestClient(app) as test_client:
        yield test_client, upload_dir


def auth_headers(client: TestClient, email: str, password: str) -> dict[str, str]:
    res = client.post("/auth/login", json={"email": email, "password": password})
    assert res.status_code == 200, res.text
    body = res.json()
    assert "token" in body and "role" in body and "name" in body
    return {"Authorization": f"Bearer {body['token']}"}


def test_no_token_returns_401(test_env):
    client, _ = test_env
    res = client.get("/tickets")
    assert res.status_code == 401


def test_invalid_login_returns_401(test_env):
    client, _ = test_env
    res = client.post("/auth/login", json={"email": "admin@campus.com", "password": "wrong"})
    assert res.status_code == 401


def test_t1_valid_ticket_creation(test_env):
    client, _ = test_env
    headers = auth_headers(client, "rep1@campus.com", "rep123")
    res = client.post(
        "/tickets",
        headers=headers,
        json={
            "title": "Monitor flickering",
            "description": "Display flickers every few seconds.",
            "category": "Hardware",
            "priority": "High",
            "location": "CSE Lab 2 - PC-08",
            "department": "CSE (AI&ML)",
        },
    )
    assert res.status_code == 201, res.text
    data = res.json()
    assert data["ticket_id"].startswith("TKT-")
    assert data["status"] == "Open"
    assert "message" in data

    detail = client.get(f"/tickets/{data['ticket_id']}", headers=headers).json()
    assert detail["overdue"] is False
    assert len(detail["history"]) == 1
    assert detail["history"][0]["new_status"] == "Open"


def test_t2_missing_fields_400(test_env):
    client, _ = test_env
    headers = auth_headers(client, "rep1@campus.com", "rep123")
    res = client.post(
        "/tickets",
        headers=headers,
        json={"title": "Incomplete ticket", "category": "Hardware"},
    )
    assert res.status_code == 400


def test_t3_invalid_category_no_ticket_created(test_env):
    client, _ = test_env
    headers = auth_headers(client, "rep1@campus.com", "rep123")
    before = len(client.get("/tickets", headers=headers).json())
    res = client.post(
        "/tickets",
        headers=headers,
        json={
            "title": "Coffee spill",
            "description": "Needs cleaning",
            "category": "Catering",
            "priority": "Low",
            "location": "Main Hall",
        },
    )
    assert res.status_code == 400
    after = len(client.get("/tickets", headers=headers).json())
    assert after == before


def test_t4_bad_and_oversized_photo_nothing_stored(test_env):
    client, upload_dir = test_env
    rep1_headers = auth_headers(client, "rep1@campus.com", "rep123")
    rep2_headers = auth_headers(client, "rep2@campus.com", "rep123")

    # Bad extension
    bad_ext = client.post(
        "/tickets/TKT-1/attachments",
        headers=rep1_headers,
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert bad_ext.status_code == 400
    assert list(upload_dir.iterdir()) == []

    # Oversized jpg (> 3MB)
    oversized = b"\xff\xd8\xff" + (b"0" * (3 * 1024 * 1024 + 10))
    too_big = client.post(
        "/tickets/TKT-1/attachments",
        headers=rep1_headers,
        files={"file": ("big.jpg", oversized, "image/jpeg")},
    )
    assert too_big.status_code == 400
    assert list(upload_dir.iterdir()) == []

    # Valid PNG
    valid_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 32)
    ok = client.post(
        "/tickets/TKT-1/attachments",
        headers=rep1_headers,
        files={"file": ("photo.png", valid_png, "image/png")},
    )
    assert ok.status_code == 201, ok.text
    stored_name = ok.json()["file_name"]
    assert stored_name.endswith(".png")
    assert stored_name != "photo.png"
    assert (upload_dir / stored_name).is_file()

    # Permitted user can download, other reporter gets 403
    dl_ok = client.get(f"/uploads/{stored_name}", headers=rep1_headers)
    assert dl_ok.status_code == 200
    dl_forbidden = client.get(f"/uploads/{stored_name}", headers=rep2_headers)
    assert dl_forbidden.status_code == 403


def test_t5_duplicate_warning(test_env):
    client, _ = test_env
    headers = auth_headers(client, "rep1@campus.com", "rep123")
    res = client.get("/tickets/duplicate-check?location=cse%20ai%20lab%20pc%2012", headers=headers)
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["duplicate_warning"] is True
    assert any(m["ticket_id"] == "TKT-1" for m in data["matches"])


def test_t6_reporter_assign_403(test_env):
    client, _ = test_env
    headers = auth_headers(client, "rep1@campus.com", "rep123")
    res = client.patch("/tickets/TKT-1/assign", headers=headers, json={"technician_id": 2})
    assert res.status_code == 403


def test_t7_assign_ok_and_history(test_env):
    client, _ = test_env
    headers = auth_headers(client, "admin@campus.com", "admin123")
    res = client.patch("/tickets/TKT-1/assign", headers=headers, json={"technician_id": 2})
    assert res.status_code == 200, res.text
    data = res.json()
    assert data["status"] == "Assigned"
    assert data["technician_id"] == 2
    assert any(h["old_status"] == "Open" and h["new_status"] == "Assigned" for h in data["history"])


def test_t8_assign_to_reporter_400(test_env):
    client, _ = test_env
    headers = auth_headers(client, "admin@campus.com", "admin123")
    res = client.patch("/tickets/TKT-1/assign", headers=headers, json={"technician_id": 4})
    assert res.status_code == 400


def test_t9_start_work(test_env):
    client, _ = test_env
    tech_headers = auth_headers(client, "tech1@campus.com", "tech123")
    res = client.patch(
        "/tickets/TKT-2/status",
        headers=tech_headers,
        json={"new_status": "In Progress", "note": "On site"},
    )
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "In Progress"


def test_t10_open_to_resolved_rejected(test_env):
    client, _ = test_env
    admin_headers = auth_headers(client, "admin@campus.com", "admin123")
    res = client.patch(
        "/tickets/TKT-1/status",
        headers=admin_headers,
        json={"new_status": "Resolved", "note": "Skipping steps"},
    )
    assert res.status_code == 400


def test_t11_resolve_without_note_rejected_stays_in_progress(test_env):
    client, _ = test_env
    tech_headers = auth_headers(client, "tech2@campus.com", "tech123")
    bad = client.patch(
        "/tickets/TKT-3/status",
        headers=tech_headers,
        json={"new_status": "Resolved", "note": "   "},
    )
    assert bad.status_code == 400
    assert client.get("/tickets/TKT-3", headers=tech_headers).json()["status"] == "In Progress"

    ok = client.patch(
        "/tickets/TKT-3/status",
        headers=tech_headers,
        json={"new_status": "Resolved", "note": "Replaced projector lamp"},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["status"] == "Resolved"
    assert ok.json()["resolution"]["resolution_note"] == "Replaced projector lamp"


def test_t12_metrics_with_known_durations(test_env):
    client, _ = test_env
    admin_headers = auth_headers(client, "admin@campus.com", "admin123")
    # Seed has TKT-4 (4.0h) and TKT-6 (2.0h). Add TKT-99 (9.0h) -> mean = (4+2+9)/3 = 5.0h.
    conn = db.get_connection()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    created = (now - timedelta(hours=9)).isoformat()
    resolved = now.isoformat()
    conn.execute(
        """
        INSERT INTO tickets (
            ticket_id, title, description, category, priority,
            location, location_norm, department, reporter_id, technician_id,
            status, created_at, updated_at, resolved_at
        ) VALUES ('TKT-99', 'Known duration', 'Test', 'Network', 'Low',
                  'Room 101', 'room101', 'CSE (AI&ML)', 4, 2, 'Resolved', ?, ?, ?)
        """,
        (created, resolved, resolved),
    )
    conn.commit()
    conn.close()

    res = client.get("/dashboard/metrics", headers=admin_headers)
    assert res.status_code == 200, res.text
    m = res.json()
    assert m["open_count"] == 4  # TKT-1, TKT-2, TKT-3, TKT-5
    assert m["unassigned_count"] == 2  # TKT-1, TKT-5
    assert m["overdue_count"] == 2  # TKT-1 (High 6h > 4h), TKT-5 (Medium 30h > 24h)
    assert m["avg_resolution_hours"] == 5.0
    assert m["by_category"]["Network"] == 3


def test_t13_unknown_id_404(test_env):
    client, _ = test_env
    admin_headers = auth_headers(client, "admin@campus.com", "admin123")
    res = client.get("/tickets/TKT-9999", headers=admin_headers)
    assert res.status_code == 404


def test_t14_double_assign_conflict_and_single_history(test_env):
    client, _ = test_env
    admin_headers = auth_headers(client, "admin@campus.com", "admin123")

    def do_assign():
        return client.patch("/tickets/TKT-1/assign", headers=admin_headers, json={"technician_id": 2})

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(do_assign)
        f2 = pool.submit(do_assign)
        r1, r2 = f1.result(), f2.result()

    codes = sorted([r1.status_code, r2.status_code])
    assert codes == [200, 409]

    detail = client.get("/tickets/TKT-1", headers=admin_headers).json()
    assign_events = [
        h for h in detail["history"] if h["old_status"] == "Open" and h["new_status"] == "Assigned"
    ]
    assert len(assign_events) == 1


def test_other_reporter_ticket_403(test_env):
    client, _ = test_env
    rep1_headers = auth_headers(client, "rep1@campus.com", "rep123")
    # TKT-2 belongs to rep2 (user_id=5), not rep1 (user_id=4)
    res = client.get("/tickets/TKT-2", headers=rep1_headers)
    assert res.status_code == 403


def test_full_e2e_reporter_signup_to_resolved(test_env):
    client, _ = test_env

    # 1. Reporter signs up -> logs in
    signup_res = client.post(
        "/auth/signup",
        json={
            "name": "Priya Student",
            "email": "priya@campus.com",
            "password": "secret",
            "department": "CSE (AI&ML)",
        },
    )
    assert signup_res.status_code == 201, signup_res.text
    assert signup_res.json()["role"] == "reporter"
    rep_headers = auth_headers(client, "priya@campus.com", "secret")

    # 2. Reporter creates a ticket -> appears for admin as Open
    create_res = client.post(
        "/tickets",
        headers=rep_headers,
        json={
            "title": "Lab keyboard broken",
            "description": "Multiple keys unresponsive on PC-09.",
            "category": "Hardware",
            "priority": "Medium",
            "location": "CSE Lab 1 - PC-09",
        },
    )
    assert create_res.status_code == 201, create_res.text
    ticket_id = create_res.json()["ticket_id"]
    assert create_res.json()["status"] == "Open"

    admin_headers = auth_headers(client, "admin@campus.com", "admin123")
    before_metrics = client.get("/dashboard/metrics", headers=admin_headers).json()
    admin_tickets = client.get("/tickets", headers=admin_headers).json()
    assert any(t["ticket_id"] == ticket_id and t["status"] == "Open" for t in admin_tickets)

    # 3. Admin assigns ticket to technician (tech1 -> user_id=2)
    assign_res = client.patch(
        f"/tickets/{ticket_id}/assign",
        headers=admin_headers,
        json={"technician_id": 2},
    )
    assert assign_res.status_code == 200, assign_res.text
    assert assign_res.json()["status"] == "Assigned"

    # 4. Technician logs in -> sees only his assigned tickets -> Start Work
    tech_headers = auth_headers(client, "tech1@campus.com", "tech123")
    tech_tickets = client.get("/tickets", headers=tech_headers).json()
    assert all(t["technician_id"] == 2 for t in tech_tickets)
    assert any(t["ticket_id"] == ticket_id for t in tech_tickets)

    start_res = client.patch(
        f"/tickets/{ticket_id}/status",
        headers=tech_headers,
        json={"new_status": "In Progress", "note": "Replacing keyboard"},
    )
    assert start_res.status_code == 200, start_res.text
    assert start_res.json()["status"] == "In Progress"

    # 5. Technician clicks Resolve + writes fix note
    resolve_res = client.patch(
        f"/tickets/{ticket_id}/status",
        headers=tech_headers,
        json={"new_status": "Resolved", "note": "Installed new USB keyboard and tested."},
    )
    assert resolve_res.status_code == 200, resolve_res.text
    assert resolve_res.json()["status"] == "Resolved"

    # 6. Reporter sees Resolved + fix note; Admin sees updated numbers
    rep_detail = client.get(f"/tickets/{ticket_id}", headers=rep_headers).json()
    assert rep_detail["status"] == "Resolved"
    assert rep_detail["resolution"]["resolution_note"] == "Installed new USB keyboard and tested."

    after_metrics = client.get("/dashboard/metrics", headers=admin_headers).json()
    assert after_metrics["open_count"] == before_metrics["open_count"] - 1
    assert after_metrics["unassigned_count"] == before_metrics["unassigned_count"] - 1


def test_portal_pages_return_200(test_env):
    client, _ = test_env
    for path in ("/", "/reporter", "/technician", "/admin"):
        res = client.get(path)
        assert res.status_code == 200, f"{path} failed: {res.status_code}"


def test_register_reporter_instant_and_password_hash_hidden(test_env):
    client, _ = test_env
    res = client.post(
        "/auth/register",
        json={
            "name": "New Reporter",
            "email": "newrep@campus.com",
            "username": "newrep",
            "password": "password123",
            "department": "CSE (AI&ML)",
            "role": "reporter",
        },
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["token"]
    assert body["approved"] is True
    assert "password_hash" not in str(body)


def test_register_technician_public_blocked_and_admin_creates_technician(test_env):
    client, _ = test_env
    # Public technician signup is rejected (403)
    reg = client.post(
        "/auth/register",
        json={
            "name": "Sam Tech",
            "email": "sam@campus.com",
            "username": "samtech",
            "password": "password123",
            "department": "Network",
            "role": "technician",
        },
    )
    assert reg.status_code == 403

    # Admin creates technician account -> technician logs in -> disabled technician rejected
    admin_headers = auth_headers(client, "admin@campus.com", "admin123")
    created = client.post(
        "/users",
        headers=admin_headers,
        json={
            "name": "Sam Tech",
            "email": "sam@campus.com",
            "username": "samtech",
            "password": "password123",
            "role": "technician",
            "department": "Network",
        },
    )
    assert created.status_code == 201
    uid = created.json()["user_id"]

    login_ok = client.post("/auth/login", json={"username": "samtech", "password": "password123"})
    assert login_ok.status_code == 200
    assert login_ok.json()["redirect_url"] == "/technician"

    assert client.patch(f"/users/{uid}/deactivate", headers=admin_headers).status_code == 200
    assert client.post("/auth/login", json={"username": "samtech", "password": "password123"}).status_code == 403


def test_register_admin_public_blocked_403_and_duplicate_username_409(test_env):
    client, _ = test_env
    bad_admin = client.post(
        "/auth/register",
        json={
            "name": "Fake Admin",
            "email": "fake@campus.com",
            "username": "fakeadmin",
            "password": "password123",
            "role": "admin",
            "invite_code": "CAMPUS-ADMIN-2026",
        },
    )
    assert bad_admin.status_code == 403

    dup_user = client.post(
        "/auth/register",
        json={
            "name": "Dup",
            "email": "unique@campus.com",
            "username": "rep1",
            "password": "password123",
            "role": "reporter",
        },
    )
    assert dup_user.status_code == 409


def test_login_by_username_and_wrong_portal_403(test_env):
    client, _ = test_env
    ok = client.post(
        "/auth/login",
        json={"username": "rep1", "password": "rep123", "portal": "reporter"},
    )
    assert ok.status_code == 200

    wrong = client.post(
        "/auth/login",
        json={"username": "rep1", "password": "rep123", "portal": "admin"},
    )
    assert wrong.status_code == 403
    assert "Please use the reporter portal" in wrong.json()["detail"]


def test_rbac_restrictions_and_progress_note(test_env):
    client, _ = test_env
    rep_headers = auth_headers(client, "rep1@campus.com", "rep123")
    tech_headers = auth_headers(client, "tech1@campus.com", "tech123")
    admin_headers = auth_headers(client, "admin@campus.com", "admin123")

    # Reporter cannot call metrics, technician-performance, or users
    assert client.get("/dashboard/metrics", headers=rep_headers).status_code == 403
    assert client.get("/dashboard/technician-performance", headers=rep_headers).status_code == 403
    assert client.get("/users", headers=rep_headers).status_code == 403
    assert client.get("/users/pending-technicians", headers=rep_headers).status_code == 403

    # Technician cannot see unassigned ticket (TKT-1 is Open)
    assert client.get("/tickets/TKT-1", headers=tech_headers).status_code == 403

    # Technician adds progress note on assigned ticket (TKT-2) without changing status
    note_res = client.post(
        "/tickets/TKT-2/notes",
        headers=tech_headers,
        json={"note": "Waiting for replacement switch"},
    )
    assert note_res.status_code == 201
    assert note_res.json()["status"] == "Assigned"
    assert any(h["note"] == "Waiting for replacement switch" for h in note_res.json()["history"])

    # password_hash never appears in /users or /dashboard/technician-performance
    assert "password_hash" not in client.get("/users", headers=admin_headers).text
    assert "password_hash" not in client.get("/dashboard/technician-performance", headers=admin_headers).text


def test_reporter_edit_cancel_and_college_categories(test_env):
    client, _ = test_env
    rep_headers = auth_headers(client, "rep1@campus.com", "rep123")
    res = client.post(
        "/tickets",
        headers=rep_headers,
        json={
            "title": "Lab outlet sparking",
            "description": "Power socket near desk 3 sparks.",
            "category": "Electrical",
            "priority": "High",
            "location": "ECE Lab 1 - Desk 3",
            "building": "ECE Block",
            "room": "Lab 1",
        },
    )
    assert res.status_code == 201, res.text
    tid = res.json()["ticket_id"]

    # Edit while Open succeeds
    edit = client.patch(
        f"/tickets/{tid}",
        headers=rep_headers,
        json={"title": "Lab outlet sparking urgently", "priority": "High"},
    )
    assert edit.status_code == 200
    assert edit.json()["title"] == "Lab outlet sparking urgently"

    # Cancel while Open succeeds
    cancel = client.patch(
        f"/tickets/{tid}/status",
        headers=rep_headers,
        json={"new_status": "Cancelled", "note": "Issue resolved itself"},
    )
    assert cancel.status_code == 200
    assert cancel.json()["status"] == "Cancelled"


def test_admin_reassign_reject_user_toggle_catalog_sla_audit_csv(test_env):
    client, _ = test_env
    admin_headers = auth_headers(client, "admin@campus.com", "admin123")

    # Reassign TKT-2 from tech1 (2) to tech2 (3)
    re_res = client.patch(
        "/tickets/TKT-2/reassign",
        headers=admin_headers,
        json={"technician_id": 3, "note": "Balancing load"},
    )
    assert re_res.status_code == 200
    assert re_res.json()["technician_id"] == 3

    # Reject TKT-5 with reason
    rej = client.patch(
        "/tickets/TKT-5/status",
        headers=admin_headers,
        json={"new_status": "Rejected", "note": "Duplicate maintenance schedule"},
    )
    assert rej.status_code == 200
    assert rej.json()["status"] == "Rejected"

    # Deactivate rep2 (user_id=5) -> login fails 403, then reactivate -> login ok
    deact = client.patch("/users/5/deactivate", headers=admin_headers)
    assert deact.status_code == 200
    assert client.post("/auth/login", json={"username": "rep2", "password": "rep123"}).status_code == 403
    act = client.patch("/users/5/activate", headers=admin_headers)
    assert act.status_code == 200
    assert client.post("/auth/login", json={"username": "rep2", "password": "rep123"}).status_code == 200

    # SLA & Catalog
    assert client.patch("/sla/High", headers=admin_headers, json={"target_hours": 2.0}).status_code == 200
    assert client.post("/categories", headers=admin_headers, json={"name": "HVAC"}).status_code == 201
    assert client.post("/departments", headers=admin_headers, json={"name": "Mechanical", "code": "MECH"}).status_code == 201
    assert client.post("/locations", headers=admin_headers, json={"department": "Mechanical", "building": "Block B", "room": "101"}).status_code == 201

    # Audit logs & CSV export & Reports summary
    audits = client.get("/audit-logs", headers=admin_headers)
    assert audits.status_code == 200
    assert len(audits.json()) >= 4

    csv_res = client.get("/reports/export.csv", headers=admin_headers)
    assert csv_res.status_code == 200
    assert "ticket_id,title,category" in csv_res.text

    rep_sum = client.get("/reports/summary", headers=admin_headers)
    assert rep_sum.status_code == 200
    assert "tickets_over_time" in rep_sum.json()


def test_phase12_16_step_e2e_with_notifications_and_logout(test_env):
    client, _ = test_env

    # 1. Register a reporter
    r_reg = client.post(
        "/auth/register",
        json={
            "name": "E2E Reporter",
            "email": "e2erep@campus.com",
            "username": "e2erep",
            "password": "password123",
            "department": "CSE (AI&ML)",
            "role": "reporter",
        },
    )
    assert r_reg.status_code == 201

    # 2. Admin creates a technician account
    admin_headers = auth_headers(client, "admin", "admin123")
    t_reg = client.post(
        "/users",
        headers=admin_headers,
        json={
            "name": "E2E Tech",
            "email": "e2etech@campus.com",
            "username": "e2etech",
            "password": "password123",
            "department": "IT Support",
            "role": "technician",
        },
    )
    assert t_reg.status_code == 201
    tech_id = t_reg.json()["user_id"]

    # 5. Log in as reporter
    rep_headers = auth_headers(client, "e2erep", "password123")

    # 6. Create a complaint
    c_res = client.post(
        "/tickets",
        headers=rep_headers,
        json={
            "title": "Oscilloscope calibration error",
            "description": "Channel 2 shows DC offset.",
            "category": "Laboratory Equipment",
            "priority": "High",
            "location": "ECE Lab 3 - Bench 4",
            "building": "ECE Block",
            "room": "Lab 3",
        },
    )
    assert c_res.status_code == 201
    tid = c_res.json()["ticket_id"]

    # 7-8. Admin assigns the complaint
    assert client.patch(f"/tickets/{tid}/assign", headers=admin_headers, json={"technician_id": tech_id}).status_code == 200

    # 9. Log in as technician
    tech_headers = auth_headers(client, "e2etech", "password123")

    # 10. Start work
    assert client.patch(f"/tickets/{tid}/status", headers=tech_headers, json={"new_status": "In Progress", "note": "On bench"}).status_code == 200

    # 11. Add a progress note
    assert client.post(f"/tickets/{tid}/notes", headers=tech_headers, json={"note": "Running self-calibration"}).status_code == 201

    # 12. Resolve the complaint
    assert client.patch(f"/tickets/{tid}/status", headers=tech_headers, json={"new_status": "Resolved", "note": "Calibrated Channel 2"}).status_code == 200

    # 13-14. Reporter confirms resolved status, resolution note, and notifications
    detail = client.get(f"/tickets/{tid}", headers=rep_headers).json()
    assert detail["status"] == "Resolved"
    assert detail["resolution"]["resolution_note"] == "Calibrated Channel 2"

    notifs = client.get("/notifications", headers=rep_headers).json()
    assert notifs["unread_count"] >= 3
    first_nid = notifs["notifications"][0]["notification_id"]
    assert client.patch(f"/notifications/{first_nid}/read", headers=rep_headers).status_code == 200

    # 15-16. Admin confirms metrics updated
    metrics = client.get("/dashboard/metrics", headers=admin_headers).json()
    assert metrics["resolved_count"] >= 3

    # Logout invalidates token
    assert client.post("/auth/logout", headers=rep_headers).status_code == 200
    assert client.get("/tickets", headers=rep_headers).status_code == 401


def test_unified_login_cookie_redirection_and_student_registration(test_env):
    client, _ = test_env

    # Student registration with year & confirm_password -> auto-authenticated + cookie set
    reg = client.post(
        "/auth/register-student",
        json={
            "name": "Aarav Student",
            "username": "aarav26",
            "email": "aarav@campus.com",
            "department": "CSE (AI&ML)",
            "year": "3rd Year",
            "password": "password123",
            "confirm_password": "password123",
        },
    )
    assert reg.status_code == 201, reg.text
    assert reg.json()["role"] == "reporter"
    assert reg.json()["redirect_url"] == "/reporter"
    assert "campusfix_session" in reg.cookies

    # Session persistence via HTTP-only cookie
    me = client.get("/auth/me")
    assert me.status_code == 200
    assert me.json()["role"] == "reporter"
    assert me.json()["redirect_url"] == "/reporter"

    # Student accessing /admin HTML redirects to /reporter; accessing /admin API returns 403
    admin_page = client.get("/admin", follow_redirects=False)
    assert admin_page.status_code == 302
    assert admin_page.headers["location"] == "/reporter"
    assert client.get("/dashboard/metrics").status_code == 403

    # Logout clears cookie and invalidates session
    assert client.post("/auth/logout").status_code == 200
    assert client.get("/auth/me").status_code == 401

    # Unified login detects Technician -> /technician
    t_login = client.post("/auth/login", json={"username": "tech1", "password": "tech123"})
    assert t_login.status_code == 200
    assert t_login.json()["redirect_url"] == "/technician"
    assert client.get("/auth/me").json()["role"] == "technician"
    assert client.get("/admin", follow_redirects=False).headers["location"] == "/technician"
    client.post("/auth/logout")

    # Unified login detects Admin -> /admin
    a_login = client.post("/auth/login", json={"username": "admin", "password": "admin123"})
    assert a_login.status_code == 200
    assert a_login.json()["redirect_url"] == "/admin"
    assert client.get("/auth/me").json()["role"] == "admin"


def test_expired_session_rejected_and_initial_accounts_env(tmp_path, monkeypatch):
    db_file = tmp_path / "env_accounts.db"
    monkeypatch.setenv("CAMPUSFIX_DB", str(db_file))
    monkeypatch.setenv("CAMPUSFIX_UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("ADMIN_USERNAME", "campusadmin")
    monkeypatch.setenv("ADMIN_PASSWORD", "StrongAdminPass!99")
    monkeypatch.setenv("TECH_PASSWORD", "StrongTechPass!99")

    with TestClient(app) as c:
        # Initial campusadmin & technician01 login works
        a_res = c.post("/auth/login", json={"username": "campusadmin", "password": "StrongAdminPass!99"})
        assert a_res.status_code == 200
        assert a_res.json()["redirect_url"] == "/admin"

        t_res = c.post("/auth/login", json={"username": "technician01", "password": "StrongTechPass!99"})
        assert t_res.status_code == 200
        assert t_res.json()["redirect_url"] == "/technician"
        tok = t_res.json()["token"]

        # Force session expiration in DB -> next request returns 401
        conn = db.get_connection(str(db_file))
        expired_iso = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        conn.execute("UPDATE sessions SET expires_at = ? WHERE token = ?", (expired_iso, tok))
        conn.commit()
        conn.close()

        assert c.get("/auth/me", headers={"Authorization": f"Bearer {tok}"}).status_code == 401


def test_profile_password_admin_reset_and_rate_limit(test_env):
    client, _ = test_env
    rep_headers = auth_headers(client, "rep1", "rep123")

    # Profile update ignores any attempt to escalate role
    prof = client.patch(
        "/auth/profile",
        headers=rep_headers,
        json={"name": "Kiran Updated", "department": "CSE (AI&ML)", "year": "4th Year", "role": "admin"},
    )
    assert prof.status_code == 200
    assert prof.json()["role"] == "reporter"
    assert prof.json()["name"] == "Kiran Updated"

    # Change password verifies current password and hashes with pbkdf2
    bad_pw = client.post(
        "/auth/change-password",
        headers=rep_headers,
        json={"current_password": "wrong", "new_password": "newpass123", "confirm_password": "newpass123"},
    )
    assert bad_pw.status_code == 401
    ok_pw = client.post(
        "/auth/change-password",
        headers=rep_headers,
        json={"current_password": "rep123", "new_password": "newpass123", "confirm_password": "newpass123"},
    )
    assert ok_pw.status_code == 200
    assert client.post("/auth/login", json={"username": "rep1", "password": "newpass123"}).status_code == 200

    # Admin edit & password reset for technician
    admin_headers = auth_headers(client, "admin", "admin123")
    assert client.patch("/users/2", headers=admin_headers, json={"name": "Ravi Senior Tech"}).status_code == 200
    assert client.post("/users/2/reset-password", headers=admin_headers, json={"new_password": "resetTech99"}).status_code == 200
    assert client.post("/auth/login", json={"username": "tech1", "password": "resetTech99"}).status_code == 200

    # Login rate limit -> 429 after 10 failures
    for _ in range(10):
        client.post("/auth/login", json={"username": "ratelimit_user", "password": "bad"})
    limited = client.post("/auth/login", json={"username": "ratelimit_user", "password": "bad"})
    assert limited.status_code == 429


def test_phase26_20_step_e2e_with_restart_persistence(tmp_path, monkeypatch):
    db_file = tmp_path / "phase26.db"
    monkeypatch.setenv("CAMPUSFIX_DB", str(db_file))
    monkeypatch.setenv("CAMPUSFIX_UPLOAD_DIR", str(tmp_path / "uploads"))

    with TestClient(app) as c1:
        # Step 2-3: Register new student -> auto-authenticated at /reporter
        reg = c1.post(
            "/auth/register-student",
            json={
                "name": "Meera Student",
                "username": "meera26",
                "email": "meera26@campus.com",
                "department": "Computer Science",
                "year": "2nd Year",
                "password": "MeeraPass123",
                "confirm_password": "MeeraPass123",
            },
        )
        assert reg.status_code == 201 and reg.json()["redirect_url"] == "/reporter"

        # Step 4: Create exact complaint
        t_res = c1.post(
            "/tickets",
            json={
                "title": "Laboratory Computer Not Working",
                "description": "Workstation PC-07 fails POST.",
                "category": "Computer / IT",
                "priority": "High",
                "department": "Computer Science",
                "building": "CS Block",
                "floor": "2nd Floor",
                "room": "Lab 1",
                "location": "Computer Laboratory",
            },
        )
        assert t_res.status_code == 201
        tid = t_res.json()["ticket_id"]
        c1.post("/auth/logout")

        # Step 5-7: Admin logs in -> sees complaint -> assigns to approved technician (tech1 = 2)
        assert c1.post("/auth/login", json={"username": "admin", "password": "admin123"}).json()["redirect_url"] == "/admin"
        assert any(t["ticket_id"] == tid for t in c1.get("/tickets").json())
        assert c1.patch(f"/tickets/{tid}/assign", json={"technician_id": 2}).status_code == 200
        c1.post("/auth/logout")

        # Step 8-14: Technician logs in -> starts work -> adds progress note -> resolves
        assert c1.post("/auth/login", json={"username": "tech1", "password": "tech123"}).json()["redirect_url"] == "/technician"
        assert c1.patch(f"/tickets/{tid}/status", json={"new_status": "In Progress", "note": "Inspecting PSU"}).status_code == 200
        assert c1.post(f"/tickets/{tid}/notes", json={"note": "Replacing faulty RAM stick"}).status_code == 201
        assert c1.patch(f"/tickets/{tid}/status", json={"new_status": "Resolved", "note": "Replaced RAM; POST passed"}).status_code == 200
        c1.post("/auth/logout")

    # Step 19-20: Restart app (new TestClient) -> verify all data persisted
    with TestClient(app) as c2:
        assert c2.post("/auth/login", json={"username": "meera26", "password": "MeeraPass123"}).status_code == 200
        detail = c2.get(f"/tickets/{tid}").json()
        assert detail["status"] == "Resolved"
        assert detail["floor"] == "2nd Floor"
        assert detail["resolution"]["resolution_note"] == "Replaced RAM; POST passed"
        assert any(n["ticket_id"] == tid for n in c2.get("/notifications").json()["notifications"])
        c2.post("/auth/logout")

        assert c2.post("/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
        metrics = c2.get("/dashboard/metrics").json()
        assert metrics["resolved_count"] >= 3
        assert metrics["sla_compliance_pct"] is not None


def test_phase11_complete_realtime_workflow_and_no_dup_notifications(test_env):
    client, _ = test_env
    rep_headers = auth_headers(client, "rep1", "rep123")
    tech_headers = auth_headers(client, "tech1", "tech123")
    admin_headers = auth_headers(client, "admin", "admin123")

    # 1. Student creates a complaint -> Admin & Technician unassigned queue see it, 1 notification each
    c_res = client.post(
        "/tickets",
        headers=rep_headers,
        json={
            "title": "Smartboard HDMI not working",
            "description": "No signal on classroom smartboard.",
            "category": "Classroom Facilities",
            "priority": "High",
            "department": "CSE (AI&ML)",
            "building": "Academic Block A",
            "floor": "1st Floor",
            "room": "Room 105",
            "location": "Block A - Room 105",
        },
    )
    assert c_res.status_code == 201
    tid = c_res.json()["ticket_id"]

    assert any(t["ticket_id"] == tid for t in client.get("/tickets", headers=admin_headers).json())
    assert any(t["ticket_id"] == tid for t in client.get("/tickets/unassigned", headers=tech_headers).json())
    assert client.get("/tickets/unassigned", headers=rep_headers).status_code == 403

    tech_created_notifs = [
        n for n in client.get("/notifications", headers=tech_headers).json()["notifications"]
        if n["ticket_id"] == tid and n["event_type"] == "ticket_created"
    ]
    assert len(tech_created_notifs) == 1

    # 2. Admin assigns technician -> removed from unassigned queue, technician notified
    assert client.patch(f"/tickets/{tid}/assign", headers=admin_headers, json={"technician_id": 2}).status_code == 200
    assert not any(t["ticket_id"] == tid for t in client.get("/tickets/unassigned", headers=tech_headers).json())
    assert any(
        n["ticket_id"] == tid and n["event_type"] == "ticket_assigned"
        for n in client.get("/notifications", headers=tech_headers).json()["notifications"]
    )
    assert client.get(f"/tickets/{tid}", headers=rep_headers).json()["technician_name"] == "Ravi Tech"

    # 3. Technician starts work -> Student & Admin see In Progress
    assert client.patch(
        f"/tickets/{tid}/status",
        headers=tech_headers,
        json={"new_status": "In Progress", "note": "Testing HDMI cable"},
    ).status_code == 200
    assert client.get(f"/tickets/{tid}", headers=rep_headers).json()["status"] == "In Progress"
    assert client.get(f"/tickets/{tid}", headers=admin_headers).json()["status"] == "In Progress"

    # 4. Technician adds progress note -> Student & Admin see it
    assert client.post(
        f"/tickets/{tid}/notes",
        headers=tech_headers,
        json={"note": "Ordered new HDMI coupler"},
    ).status_code == 201
    assert any(h["note"] == "Ordered new HDMI coupler" for h in client.get(f"/tickets/{tid}", headers=rep_headers).json()["history"])
    assert any(h["note"] == "Ordered new HDMI coupler" for h in client.get(f"/tickets/{tid}", headers=admin_headers).json()["history"])

    # 5. Technician resolves complaint -> Student & Admin see Resolved + note
    assert client.patch(
        f"/tickets/{tid}/status",
        headers=tech_headers,
        json={"new_status": "Resolved", "note": "Replaced HDMI coupler and verified display"},
    ).status_code == 200
    assert client.get(f"/tickets/{tid}", headers=rep_headers).json()["status"] == "Resolved"
    assert any(
        n["ticket_id"] == tid and n["event_type"] == "ticket_resolved"
        for n in client.get("/notifications", headers=rep_headers).json()["notifications"]
    )

    # 6. Overdue filter works on GET /tickets
    overdue_list = client.get("/tickets?overdue_only=true", headers=admin_headers).json()
    assert all(t["overdue"] is True for t in overdue_list)

    # 7. SSE /events?since=0 delivers missed update event
    with client.stream("GET", "/events?since=0", headers=admin_headers) as sse_res:
        assert sse_res.status_code == 200
        lines = []
        for line in sse_res.iter_lines():
            if line:
                lines.append(line)
            if len(lines) >= 2:
                break
        assert any('"type": "connected"' in ln for ln in lines)
        assert any('"type": "update"' in ln for ln in lines)


def test_pdf_reports_technician_and_admin_isolation_and_filters(test_env):
    client, _ = test_env
    rep_headers = auth_headers(client, "rep1", "rep123")
    tech1_headers = auth_headers(client, "tech1", "tech123")
    admin_headers = auth_headers(client, "admin", "admin123")

    # Unauthorized roles blocked
    assert client.get("/reports/technician.pdf", headers=rep_headers).status_code == 403
    assert client.get("/reports/admin.pdf", headers=rep_headers).status_code == 403
    assert client.get("/reports/admin.pdf", headers=tech1_headers).status_code == 403

    # Technician downloads own PDF (valid %PDF header)
    t_pdf = client.get("/reports/technician.pdf?period=all", headers=tech1_headers)
    assert t_pdf.status_code == 200
    assert t_pdf.headers["content-type"] == "application/pdf"
    assert t_pdf.content.startswith(b"%PDF-")

    # Empty date range still produces a valid PDF cleanly
    empty_pdf = client.get("/reports/technician.pdf?period=custom&date_from=2099-01-01&date_to=2099-01-02", headers=tech1_headers)
    assert empty_pdf.status_code == 200
    assert empty_pdf.content.startswith(b"%PDF-")

    # Invalid date range returns 400
    assert client.get("/reports/technician.pdf?date_from=2026-12-31&date_to=2026-01-01", headers=tech1_headers).status_code == 400

    # Admin downloads all 5 report types
    for rtype in ("complete", "technician_performance", "department", "resolved", "pending"):
        a_pdf = client.get(f"/reports/admin.pdf?report_type={rtype}", headers=admin_headers)
        assert a_pdf.status_code == 200
        assert a_pdf.headers["content-type"] == "application/pdf"
        assert a_pdf.content.startswith(b"%PDF-")

    # Large report (35 tickets -> multi-page PDF)
    for i in range(30):
        client.post(
            "/tickets",
            headers=rep_headers,
            json={
                "title": f"Bulk Lab Issue {i} <script>alert(1)</script>",
                "description": "Long description " * 5,
                "category": "Computer / IT",
                "priority": "Medium",
                "location": f"Lab {i}",
            },
        )
    large_pdf = client.get("/reports/admin.pdf?report_type=complete", headers=admin_headers)
    assert large_pdf.status_code == 200
    assert large_pdf.content.startswith(b"%PDF-")
    assert len(large_pdf.content) > 5000
