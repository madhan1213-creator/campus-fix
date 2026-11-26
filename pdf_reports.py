import io
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

import service

BRAND_GREEN = colors.HexColor("#16a34a")
DARK_TEXT = colors.HexColor("#111827")
MUTED_TEXT = colors.HexColor("#4b5563")
BORDER_GRAY = colors.HexColor("#d1d5db")
SOFT_BG = colors.HexColor("#f3f4f6")
GREEN_SOFT = colors.HexColor("#f0fdf4")


class NumberedCanvas(canvas.Canvas):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._saved_page_states = []

    def showPage(self):
        self._saved_page_states.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        num_pages = len(self._saved_page_states)
        for state in self._saved_page_states:
            self.__dict__.update(state)
            self._draw_footer(num_pages)
            super().showPage()
        super().save()

    def _draw_footer(self, page_count: int) -> None:
        self.saveState()
        self.setFont("Helvetica", 8)
        self.setFillColor(MUTED_TEXT)
        self.drawString(15 * mm, 10 * mm, "CampusFix — Smart Campus Issue Management System")
        self.drawRightString(A4[0] - 15 * mm, 10 * mm, f"Page {self._pageNumber} of {page_count}")
        self.restoreState()


def _p(text: Any, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(text if text is not None else "-")).replace("\n", "<br/>"), style)


def _resolve_date_range(
    period: str | None,
    date_from: str | None,
    date_to: str | None,
) -> tuple[str | None, str | None, str]:
    now_date = datetime.now(timezone.utc).date()
    p = (period or "all").strip().lower()
    if p == "today":
        d = now_date.isoformat()
        return d, d, f"Today ({d})"
    if p == "week":
        start = (now_date - timedelta(days=7)).isoformat()
        end = now_date.isoformat()
        return start, end, f"This Week ({start} to {end})"
    if p == "month":
        start = now_date.replace(day=1).isoformat()
        end = now_date.isoformat()
        return start, end, f"This Month ({start} to {end})"
    if p == "custom" or date_from or date_to:
        if date_from and date_to and date_from > date_to:
            raise service.ServiceError(400, "date_from cannot be after date_to")
        label = f"{date_from or 'Start'} to {date_to or 'Present'}"
        return date_from, date_to, label
    return None, None, "All Time"


def _ticket_dates_and_notes(conn: sqlite3.Connection, ticket_id: str) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT h.old_status, h.new_status, h.note, h.changed_at, u.name AS actor_name
        FROM ticket_history h
        JOIN users u ON h.changed_by = u.user_id
        WHERE h.ticket_id = ?
        ORDER BY h.history_id ASC
        """,
        (ticket_id,),
    ).fetchall()
    start_date = "-"
    progress_notes: list[str] = []
    for r in rows:
        if r["new_status"] == "In Progress" and r["old_status"] == "Assigned" and start_date == "-":
            start_date = r["changed_at"][:19].replace("T", " ")
        if r["old_status"] == r["new_status"] and r["note"]:
            progress_notes.append(f"[{r['changed_at'][:10]}] {r['note']}")

    res_row = conn.execute(
        "SELECT resolution_note, resolved_at FROM resolutions WHERE ticket_id = ? ORDER BY resolution_id DESC LIMIT 1",
        (ticket_id,),
    ).fetchone()
    res_note = res_row["resolution_note"] if res_row else "-"
    return {
        "work_start": start_date,
        "progress_notes": "\n".join(progress_notes) if progress_notes else "-",
        "resolution_note": res_note,
    }


def _build_styles():
    base = getSampleStyleSheet()
    return {
        "title": ParagraphStyle("CFTitle", parent=base["Heading1"], fontSize=16, textColor=BRAND_GREEN, spaceAfter=4),
        "subtitle": ParagraphStyle("CFSub", parent=base["Normal"], fontSize=9, textColor=MUTED_TEXT, spaceAfter=8),
        "h2": ParagraphStyle("CFH2", parent=base["Heading2"], fontSize=11, textColor=DARK_TEXT, spaceBefore=8, spaceAfter=4),
        "cell": ParagraphStyle("CFCell", parent=base["Normal"], fontSize=7.5, leading=9.5, textColor=DARK_TEXT),
        "cell_bold": ParagraphStyle("CFCellB", parent=base["Normal"], fontSize=7.5, leading=9.5, textColor=DARK_TEXT, fontName="Helvetica-Bold"),
    }


def generate_technician_pdf(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    period: str | None = "all",
    date_from: str | None = None,
    date_to: str | None = None,
    status: str | None = None,
) -> bytes:
    if user["role"] != "technician":
        raise service.ServiceError(403, "Only technicians can download their technician work report")

    d_from, d_to, period_label = _resolve_date_range(period, date_from, date_to)
    if status and status not in service.STATUSES:
        raise service.ServiceError(400, "Invalid status filter")

    tickets = service.list_tickets(
        conn,
        user,
        status=status or None,
        date_from=d_from,
        date_to=d_to,
    )

    total_assigned = len(tickets)
    total_completed = sum(1 for t in tickets if t["status"] == "Resolved")
    total_in_progress = sum(1 for t in tickets if t["status"] == "In Progress")
    total_overdue = sum(1 for t in tickets if t["overdue"])

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=14 * mm,
        bottomMargin=16 * mm,
    )
    styles = _build_styles()
    gen_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    story = [
        _p("CampusFix — Technician Work Report", styles["title"]),
        _p(
            f"Technician: {user['name']} (@{user['username']}) | Dept: {user['department']} | "
            f"Period: {period_label} | Generated: {gen_ts}",
            styles["subtitle"],
        ),
    ]

    summary_data = [
        [_p("Total Assigned", styles["cell_bold"]), _p("Completed", styles["cell_bold"]), _p("In Progress", styles["cell_bold"]), _p("Overdue", styles["cell_bold"])],
        [_p(total_assigned, styles["cell"]), _p(total_completed, styles["cell"]), _p(total_in_progress, styles["cell"]), _p(total_overdue, styles["cell"])],
    ]
    summary_tbl = Table(summary_data, colWidths=[45 * mm, 45 * mm, 45 * mm, 45 * mm])
    summary_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), GREEN_SOFT),
        ("BOX", (0, 0), (-1, -1), 0.6, BORDER_GRAY),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, BORDER_GRAY),
        ("PADDING", (0, 0), (-1, -1), 5),
    ]))
    story.extend([summary_tbl, Spacer(1, 6 * mm), _p("Work Records", styles["h2"])])

    if not tickets:
        story.append(_p("No complaints match the selected filters.", styles["subtitle"]))
    else:
        rows = [[
            _p("Ticket / Title", styles["cell_bold"]),
            _p("Cat / Dept / Loc", styles["cell_bold"]),
            _p("Priority / Status", styles["cell_bold"]),
            _p("Dates (Asg / Start / Res)", styles["cell_bold"]),
            _p("Progress & Resolution Notes", styles["cell_bold"]),
        ]]
        for t in tickets:
            extra = _ticket_dates_and_notes(conn, t["ticket_id"])
            asg_dt = (t.get("assigned_at") or "-")[:19].replace("T", " ")
            res_dt = (t.get("resolved_at") or "-")[:19].replace("T", " ")
            rows.append([
                _p(f"{t['ticket_id']}\n{t['title']}", styles["cell"]),
                _p(f"{t['category']}\n{t['department']}\n{t['location']}", styles["cell"]),
                _p(f"{t['priority']}\n{t['status']}" + (" (OVERDUE)" if t["overdue"] else ""), styles["cell"]),
                _p(f"Asg: {asg_dt}\nStart: {extra['work_start']}\nRes: {res_dt}", styles["cell"]),
                _p(f"Notes: {extra['progress_notes']}\nResolution: {extra['resolution_note']}", styles["cell"]),
            ])

        tbl = Table(rows, colWidths=[34 * mm, 34 * mm, 26 * mm, 38 * mm, 52 * mm], repeatRows=1)
        tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), SOFT_BG),
            ("BOX", (0, 0), (-1, -1), 0.6, BORDER_GRAY),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, BORDER_GRAY),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("PADDING", (0, 0), (-1, -1), 4),
        ]))
        story.append(tbl)

    doc.build(story, canvasmaker=NumberedCanvas)
    return buf.getvalue()


def generate_admin_pdf(
    conn: sqlite3.Connection,
    user: dict[str, Any],
    report_type: str = "complete",
    period: str | None = "all",
    date_from: str | None = None,
    date_to: str | None = None,
    department: str | None = None,
    category: str | None = None,
    priority: str | None = None,
    status: str | None = None,
    technician_id: int | None = None,
) -> bytes:
    if user["role"] != "admin":
        raise service.ServiceError(403, "Only admins can download campus-wide PDF reports")

    valid_types = {"complete", "technician_performance", "department", "resolved", "pending"}
    rtype = (report_type or "complete").strip().lower()
    if rtype not in valid_types:
        raise service.ServiceError(400, f"Invalid report_type. Must be one of: {', '.join(sorted(valid_types))}")

    d_from, d_to, period_label = _resolve_date_range(period, date_from, date_to)
    if priority and priority not in service.PRIORITIES:
        raise service.ServiceError(400, "Invalid priority filter")
    if status and status not in service.STATUSES:
        raise service.ServiceError(400, "Invalid status filter")

    effective_status = status
    if rtype == "resolved":
        effective_status = "Resolved"

    tickets = service.list_tickets(
        conn,
        user,
        department=department or None,
        priority=priority or None,
        category=category or None,
        status=effective_status or None,
        technician_id=technician_id,
        date_from=d_from,
        date_to=d_to,
    )
    if rtype == "pending":
        tickets = [t for t in tickets if t["status"] in service.ACTIVE_STATUSES]

    metrics = service.get_dashboard_metrics(conn, user)
    tech_perf = service.get_technician_performance(conn, user)

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=14 * mm,
        bottomMargin=16 * mm,
    )
    styles = _build_styles()
    gen_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    title_map = {
        "complete": "Complete Campus Complaint Report",
        "technician_performance": "Technician Performance Report",
        "department": "Department Complaint Report",
        "resolved": "Resolved Complaints Report",
        "pending": "Pending Complaints Report",
    }

    story = [
        _p(f"CampusFix — {title_map[rtype]}", styles["title"]),
        _p(
            f"Generated by: {user['name']} | Date Range: {period_label} | Generated: {gen_ts}",
            styles["subtitle"],
        ),
    ]

    # Campus Summary
    summary_rows = [
        [
            _p("Total", styles["cell_bold"]), _p("Open", styles["cell_bold"]), _p("Assigned", styles["cell_bold"]),
            _p("In Progress", styles["cell_bold"]), _p("Resolved", styles["cell_bold"]), _p("Rejected", styles["cell_bold"]),
            _p("Overdue", styles["cell_bold"]), _p("Avg Res (h)", styles["cell_bold"]),
        ],
        [
            _p(metrics["total_count"], styles["cell"]), _p(metrics["open_status_count"], styles["cell"]), _p(metrics["assigned_count"], styles["cell"]),
            _p(metrics["in_progress_count"], styles["cell"]), _p(metrics["resolved_count"], styles["cell"]), _p(metrics["rejected_count"], styles["cell"]),
            _p(metrics["overdue_count"], styles["cell"]), _p(metrics["avg_resolution_hours"] if metrics["avg_resolution_hours"] is not None else "N/A", styles["cell"]),
        ],
    ]
    summary_tbl = Table(summary_rows, colWidths=[23 * mm] * 8)
    summary_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), GREEN_SOFT),
        ("BOX", (0, 0), (-1, -1), 0.6, BORDER_GRAY),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, BORDER_GRAY),
        ("PADDING", (0, 0), (-1, -1), 4),
    ]))
    story.extend([summary_tbl, Spacer(1, 5 * mm)])

    # Breakdowns: Category / Department / Priority
    cat_str = ", ".join(f"{k}: {v}" for k, v in metrics["by_category"].items()) or "None"
    dept_str = ", ".join(f"{k}: {v}" for k, v in metrics["by_department"].items()) or "None"
    prio_str = ", ".join(f"{k}: {v}" for k, v in metrics["by_priority"].items()) or "None"
    bk_tbl = Table(
        [
            [_p("By Category", styles["cell_bold"]), _p(cat_str, styles["cell"])],
            [_p("By Department", styles["cell_bold"]), _p(dept_str, styles["cell"])],
            [_p("By Priority", styles["cell_bold"]), _p(prio_str, styles["cell"])],
        ],
        colWidths=[34 * mm, 150 * mm],
    )
    bk_tbl.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.5, BORDER_GRAY),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, BORDER_GRAY),
        ("PADDING", (0, 0), (-1, -1), 4),
    ]))
    story.extend([bk_tbl, Spacer(1, 5 * mm)])

    # Technician Workload & Performance
    story.append(_p("Technician Workload & Performance", styles["h2"]))
    if not tech_perf:
        story.append(_p("No active technicians found.", styles["subtitle"]))
    else:
        t_rows = [[
            _p("Technician", styles["cell_bold"]), _p("Dept", styles["cell_bold"]),
            _p("Assigned", styles["cell_bold"]), _p("In Progress", styles["cell_bold"]),
            _p("Solved", styles["cell_bold"]), _p("Solved %", styles["cell_bold"]),
            _p("Avg Hrs", styles["cell_bold"]),
        ]]
        for p in tech_perf:
            t_rows.append([
                _p(f"{p['name']} (@{p['username']})", styles["cell"]),
                _p(p["department"], styles["cell"]),
                _p(p["assigned_count"], styles["cell"]),
                _p(p["in_progress_count"], styles["cell"]),
                _p(p["solved_count"], styles["cell"]),
                _p(f"{p['solved_pct']}%", styles["cell"]),
                _p(p["avg_resolution_hours"] if p["avg_resolution_hours"] is not None else "N/A", styles["cell"]),
            ])
        t_tbl = Table(t_rows, colWidths=[44 * mm, 30 * mm, 20 * mm, 24 * mm, 20 * mm, 22 * mm, 24 * mm], repeatRows=1)
        t_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), SOFT_BG),
            ("BOX", (0, 0), (-1, -1), 0.5, BORDER_GRAY),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, BORDER_GRAY),
            ("PADDING", (0, 0), (-1, -1), 4),
        ]))
        story.extend([t_tbl, Spacer(1, 5 * mm)])

    # Individual Complaint Details
    if rtype != "technician_performance":
        story.append(_p(f"Complaint Details ({len(tickets)} records)", styles["h2"]))
        if not tickets:
            story.append(_p("No complaints match the selected filters.", styles["subtitle"]))
        else:
            c_rows = [[
                _p("Ticket / Title", styles["cell_bold"]),
                _p("Cat / Dept / Loc", styles["cell_bold"]),
                _p("Priority / Status", styles["cell_bold"]),
                _p("Reporter / Tech", styles["cell_bold"]),
                _p("History / Resolution", styles["cell_bold"]),
            ]]
            for t in tickets:
                extra = _ticket_dates_and_notes(conn, t["ticket_id"])
                c_rows.append([
                    _p(f"{t['ticket_id']}\n{t['title']}", styles["cell"]),
                    _p(f"{t['category']}\n{t['department']}\n{t['location']}", styles["cell"]),
                    _p(f"{t['priority']}\n{t['status']}" + (" (OVERDUE)" if t["overdue"] else ""), styles["cell"]),
                    _p(f"Rep: {t.get('reporter_name', '-')}\nTech: {t.get('technician_name') or 'Unassigned'}", styles["cell"]),
                    _p(f"Created: {t['created_at'][:10]}\nResolution: {extra['resolution_note']}", styles["cell"]),
                ])
            c_tbl = Table(c_rows, colWidths=[34 * mm, 36 * mm, 26 * mm, 36 * mm, 52 * mm], repeatRows=1)
            c_tbl.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), SOFT_BG),
                ("BOX", (0, 0), (-1, -1), 0.5, BORDER_GRAY),
                ("INNERGRID", (0, 0), (-1, -1), 0.4, BORDER_GRAY),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("PADDING", (0, 0), (-1, -1), 4),
            ]))
            story.append(c_tbl)

    doc.build(story, canvasmaker=NumberedCanvas)
    return buf.getvalue()
