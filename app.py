import asyncio
import json
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, File, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import db
import pdf_reports
import service

COOKIE_NAME = "campusfix_session"
_event_version = 0


def _bump_event() -> None:
    global _event_version
    _event_version += 1


def get_upload_dir() -> str:
    return os.environ.get("CAMPUSFIX_UPLOAD_DIR", "uploads")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    os.makedirs(get_upload_dir(), exist_ok=True)
    db.init_db(db.get_db_path())
    yield


app = FastAPI(title="CampusFix API", lifespan=lifespan)

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
if os.path.isdir(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def get_conn():
    conn = db.get_connection(db.get_db_path())
    try:
        yield conn
    finally:
        conn.close()


def _extract_token(authorization: str | None, request: Request | None = None) -> str | None:
    if authorization:
        parts = authorization.split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    if request is not None:
        cookie_tok = request.cookies.get(COOKIE_NAME)
        if cookie_tok:
            return cookie_tok.strip()
    return None


def _set_session_cookie(response: Response, token: str) -> None:
    max_age = int(service.get_session_ttl_hours() * 3600)
    secure_flag = os.environ.get("COOKIE_SECURE", "false").lower() == "true"
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=secure_flag,
        path="/",
        max_age=max_age,
    )


def get_current_user(
    request: Request,
    authorization: str | None = Header(default=None),
    conn=Depends(get_conn),
) -> dict[str, Any]:
    token = _extract_token(authorization, request)
    try:
        return service.authenticate_token(conn, token)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


class LoginRequest(BaseModel):
    email: str | None = None
    username: str | None = None
    password: str
    portal: str | None = None


class RegisterRequest(BaseModel):
    name: str = ""
    email: str = ""
    username: str = ""
    password: str = ""
    department: str | None = "General"
    role: str = "reporter"
    invite_code: str | None = None


class StudentRegisterRequest(BaseModel):
    name: str = ""
    username: str = ""
    email: str = ""
    password: str = ""
    confirm_password: str = ""
    department: str = ""
    year: str = ""


class SignupRequest(BaseModel):
    name: str = ""
    email: str = ""
    password: str = ""
    department: str | None = "General"


class AdminCreateUserRequest(BaseModel):
    name: str = ""
    email: str = ""
    username: str = ""
    password: str = ""
    role: str = "technician"
    department: str | None = "IT Support"


class CreateTicketRequest(BaseModel):
    title: str | None = None
    description: str | None = None
    category: str | None = None
    priority: str | None = None
    location: str | None = None
    building: str | None = ""
    floor: str | None = ""
    room: str | None = ""
    department: str | None = None


class UpdateTicketRequest(BaseModel):
    title: str | None = None
    description: str | None = None
    category: str | None = None
    priority: str | None = None
    location: str | None = None
    building: str | None = None
    floor: str | None = None
    room: str | None = None
    department: str | None = None


class ProfileUpdateRequest(BaseModel):
    name: str | None = None
    department: str | None = None
    year: str | None = None


class ChangePasswordRequest(BaseModel):
    current_password: str = ""
    new_password: str = ""
    confirm_password: str = ""


class AdminUpdateUserRequest(BaseModel):
    name: str | None = None
    email: str | None = None
    department: str | None = None


class AdminResetPasswordRequest(BaseModel):
    new_password: str = ""


class AssignTicketRequest(BaseModel):
    technician_id: int | str | None = None
    note: str | None = None


class StatusTransitionRequest(BaseModel):
    new_status: str
    note: str | None = None


class NoteRequest(BaseModel):
    note: str = ""


class CategoryRequest(BaseModel):
    name: str = ""
    description: str = ""


class DepartmentRequest(BaseModel):
    name: str = ""
    code: str = ""


class LocationRequest(BaseModel):
    department: str = ""
    building: str = ""
    room: str = ""


class SlaUpdateRequest(BaseModel):
    target_hours: float


def _serve_portal_for_role(request: Request, conn, required_role: str, filename: str):
    token = _extract_token(None, request)
    if not token:
        return RedirectResponse("/", status_code=302)
    try:
        user = service.authenticate_token(conn, token)
    except service.ServiceError:
        resp = RedirectResponse("/", status_code=302)
        resp.delete_cookie(COOKIE_NAME, path="/")
        return resp
    if user["role"] != required_role:
        return RedirectResponse(service.ROLE_REDIRECT[user["role"]], status_code=302)
    return FileResponse(os.path.join(STATIC_DIR, filename))


@app.get("/")
def serve_index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"))


@app.get("/reporter")
def serve_reporter(request: Request, conn=Depends(get_conn)):
    return _serve_portal_for_role(request, conn, "reporter", "reporter.html")


@app.get("/technician")
def serve_technician(request: Request, conn=Depends(get_conn)):
    return _serve_portal_for_role(request, conn, "technician", "technician.html")


@app.get("/admin")
def serve_admin(request: Request, conn=Depends(get_conn)):
    return _serve_portal_for_role(request, conn, "admin", "admin.html")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/auth/register", status_code=201)
def register(payload: RegisterRequest, response: Response, conn=Depends(get_conn)):
    try:
        res = service.register_user(conn, payload.model_dump())
        if res.get("token"):
            _set_session_cookie(response, res["token"])
        _bump_event()
        return res
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.post("/auth/register-student", status_code=201)
def register_student(payload: StudentRegisterRequest, response: Response, conn=Depends(get_conn)):
    try:
        res = service.register_student(conn, payload.model_dump())
        _set_session_cookie(response, res["token"])
        _bump_event()
        return res
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.post("/auth/signup", status_code=201)
def signup(payload: SignupRequest, conn=Depends(get_conn)):
    try:
        return service.signup_reporter(
            conn, payload.name, payload.email, payload.password, payload.department
        )
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.post("/auth/login")
def login(payload: LoginRequest, request: Request, response: Response, conn=Depends(get_conn)):
    identifier = payload.username or payload.email or ""
    client_ip = request.client.host if request.client else "local"
    try:
        res = service.login_user(conn, identifier, payload.password, portal=payload.portal, client_ip=client_ip)
        _set_session_cookie(response, res["token"])
        return res
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.patch("/auth/profile")
def update_profile(
    payload: ProfileUpdateRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.update_profile(conn, user, payload.model_dump())
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.post("/auth/change-password")
def change_password(
    payload: ChangePasswordRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.change_password(
            conn, user, payload.current_password, payload.new_password, payload.confirm_password
        )
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/auth/me")
def auth_me(user: dict[str, Any] = Depends(get_current_user)):
    return {
        "user": user,
        "role": user["role"],
        "redirect_url": service.ROLE_REDIRECT[user["role"]],
    }


@app.post("/auth/logout")
def logout(
    request: Request,
    response: Response,
    authorization: str | None = Header(default=None),
    conn=Depends(get_conn),
):
    token = _extract_token(authorization, request)
    res = service.logout_token(conn, token)
    response.delete_cookie(COOKIE_NAME, path="/")
    return res


@app.get("/events")
async def sse_events(
    request: Request,
    token: str | None = Query(default=None),
    since: int | None = Query(default=None),
):
    tok = token or request.cookies.get(COOKIE_NAME)
    conn = db.get_connection(db.get_db_path())
    try:
        service.authenticate_token(conn, tok)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    finally:
        conn.close()

    async def event_stream():
        last_ver = since if since is not None else _event_version
        yield f"data: {json.dumps({'type': 'connected', 'version': _event_version})}\n\n"
        if _event_version != last_ver:
            last_ver = _event_version
            yield f"data: {json.dumps({'type': 'update', 'version': last_ver})}\n\n"
        while True:
            if await request.is_disconnected():
                break
            await asyncio.sleep(1.0)
            if _event_version != last_ver:
                last_ver = _event_version
                yield f"data: {json.dumps({'type': 'update', 'version': last_ver})}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@app.post("/tickets", status_code=201)
def create_ticket(
    payload: CreateTicketRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        res = service.create_ticket(conn, user, payload.model_dump())
        _bump_event()
        return res
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/tickets")
def list_tickets(
    department: str | None = Query(default=None),
    priority: str | None = Query(default=None),
    category: str | None = Query(default=None),
    status: str | None = Query(default=None),
    technician_id: int | None = Query(default=None),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    q: str | None = Query(default=None),
    sort_by: str | None = Query(default=None),
    limit: int | None = Query(default=None),
    offset: int = Query(default=0),
    overdue_only: bool = Query(default=False),
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.list_tickets(
            conn,
            user,
            department=department,
            priority=priority,
            category=category,
            status=status,
            technician_id=technician_id,
            date_from=date_from,
            date_to=date_to,
            q=q,
            sort_by=sort_by,
            limit=limit,
            offset=offset,
            overdue_only=overdue_only,
        )
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/tickets/unassigned")
def list_unassigned(
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.list_unassigned_tickets(conn, user)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/tickets/duplicate-check")
def duplicate_check(
    location: str = Query(default=""),
    _user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    return service.check_duplicate_location(conn, location)


@app.get("/tickets/{ticket_id}")
def get_ticket(
    ticket_id: str,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.get_ticket_detail(conn, user, ticket_id)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.patch("/tickets/{ticket_id}")
def update_ticket(
    ticket_id: str,
    payload: UpdateTicketRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.update_ticket_by_reporter(conn, user, ticket_id, payload.model_dump())
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.patch("/tickets/{ticket_id}/assign")
def assign_ticket(
    ticket_id: str,
    payload: AssignTicketRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        res = service.assign_ticket(conn, user, ticket_id, payload.technician_id, payload.note)
        _bump_event()
        return res
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.patch("/tickets/{ticket_id}/reassign")
def reassign_ticket(
    ticket_id: str,
    payload: AssignTicketRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.reassign_ticket(conn, user, ticket_id, payload.technician_id, payload.note)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.patch("/tickets/{ticket_id}/status")
def transition_status(
    ticket_id: str,
    payload: StatusTransitionRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        res = service.transition_ticket_status(conn, user, ticket_id, payload.new_status, payload.note)
        _bump_event()
        return res
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.post("/tickets/{ticket_id}/notes", status_code=201)
def add_note(
    ticket_id: str,
    payload: NoteRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        res = service.add_ticket_note(conn, user, ticket_id, payload.note)
        _bump_event()
        return res
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.post("/tickets/{ticket_id}/attachments", status_code=201)
async def upload_attachment(
    ticket_id: str,
    file: UploadFile = File(...),
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    content = await file.read()
    try:
        return service.add_attachment(
            conn,
            user,
            ticket_id,
            file.filename or "",
            file.content_type,
            content,
            get_upload_dir(),
        )
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/uploads/{filename}")
def download_attachment(
    filename: str,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        info = service.get_attachment_for_download(conn, user, filename, get_upload_dir())
        return FileResponse(info["file_path"], media_type=info["file_type"], filename=info["file_name"])
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/dashboard/metrics")
def dashboard_metrics(
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.get_dashboard_metrics(conn, user)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/dashboard/technician-performance")
def technician_performance(
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.get_technician_performance(conn, user)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/technicians")
def get_technicians(
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.list_technicians(conn, user)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/users")
def get_users(
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.list_users(conn, user)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.post("/users", status_code=201)
def create_user(
    payload: AdminCreateUserRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.create_user_by_admin(conn, user, payload.model_dump())
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/users/pending-technicians")
def pending_technicians(
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.list_pending_technicians(conn, user)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.patch("/users/{target_user_id}/approve")
def approve_user(
    target_user_id: int,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.approve_user(conn, user, target_user_id)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.patch("/users/{target_user_id}/reject")
def reject_user(
    target_user_id: int,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.reject_user(conn, user, target_user_id)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.patch("/users/{target_user_id}/activate")
def activate_user(
    target_user_id: int,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.set_user_active(conn, user, target_user_id, True)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.patch("/users/{target_user_id}/deactivate")
def deactivate_user(
    target_user_id: int,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.set_user_active(conn, user, target_user_id, False)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.patch("/users/{target_user_id}")
def admin_edit_user(
    target_user_id: int,
    payload: AdminUpdateUserRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.admin_update_user(conn, user, target_user_id, payload.model_dump())
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.post("/users/{target_user_id}/reset-password")
def admin_reset_pw(
    target_user_id: int,
    payload: AdminResetPasswordRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.admin_reset_password(conn, user, target_user_id, payload.new_password)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/notifications")
def get_notifications(
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    return service.list_notifications(conn, user)


@app.patch("/notifications/{notification_id}/read")
def read_notification(
    notification_id: int,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.mark_notification_read(conn, user, notification_id)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.post("/notifications/read-all")
def read_all_notifications(
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    return service.mark_all_notifications_read(conn, user)


@app.get("/categories")
def get_categories(conn=Depends(get_conn)):
    return service.list_categories(conn)


@app.post("/categories", status_code=201)
def add_category(
    payload: CategoryRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.create_category(conn, user, payload.name, payload.description)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/departments")
def get_departments(conn=Depends(get_conn)):
    return service.list_departments(conn)


@app.post("/departments", status_code=201)
def add_department(
    payload: DepartmentRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.create_department(conn, user, payload.name, payload.code)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/locations")
def get_locations(conn=Depends(get_conn)):
    return service.list_locations(conn)


@app.post("/locations", status_code=201)
def add_location(
    payload: LocationRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.create_location(conn, user, payload.department, payload.building, payload.room)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/sla")
def get_sla(conn=Depends(get_conn)):
    return service.list_sla(conn)


@app.patch("/sla/{priority}")
def patch_sla(
    priority: str,
    payload: SlaUpdateRequest,
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.update_sla(conn, user, priority, payload.target_hours)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/audit-logs")
def get_audit_logs(
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.list_audit_logs(conn, user)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/reports/summary")
def reports_summary(
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        return service.get_reports_summary(conn, user)
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/reports/export.csv")
def export_csv(
    status: str | None = Query(default=None),
    priority: str | None = Query(default=None),
    category: str | None = Query(default=None),
    department: str | None = Query(default=None),
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        csv_text = service.export_tickets_csv(
            conn, user, status=status, priority=priority, category=category, department=department
        )
        return Response(
            content=csv_text,
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=campusfix_report.csv"},
        )
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/reports/technician.pdf")
def export_technician_pdf(
    period: str | None = Query(default="all"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    status: str | None = Query(default=None),
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        pdf_bytes = pdf_reports.generate_technician_pdf(
            conn, user, period=period, date_from=date_from, date_to=date_to, status=status
        )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": "attachment; filename=campusfix_technician_report.pdf"},
        )
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@app.get("/reports/admin.pdf")
def export_admin_pdf(
    report_type: str = Query(default="complete"),
    period: str | None = Query(default="all"),
    date_from: str | None = Query(default=None),
    date_to: str | None = Query(default=None),
    department: str | None = Query(default=None),
    category: str | None = Query(default=None),
    priority: str | None = Query(default=None),
    status: str | None = Query(default=None),
    technician_id: int | None = Query(default=None),
    user: dict[str, Any] = Depends(get_current_user),
    conn=Depends(get_conn),
):
    try:
        pdf_bytes = pdf_reports.generate_admin_pdf(
            conn,
            user,
            report_type=report_type,
            period=period,
            date_from=date_from,
            date_to=date_to,
            department=department,
            category=category,
            priority=priority,
            status=status,
            technician_id=technician_id,
        )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f"attachment; filename=campusfix_{report_type}_report.pdf"},
        )
    except service.ServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
