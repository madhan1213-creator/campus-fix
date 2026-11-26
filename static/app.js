const PORTAL = document.documentElement.dataset.portal || "login";

const state = {
  user: null,
  activeTab: "dashboard",
  technicians: [],
  hasDuplicates: false,
  dupMatches: [],
  noteModalCallback: null,
  confirmCallback: null,
  lastStatuses: {},
  pollTimer: null,
  eventSource: null,
};

const $ = (id) => document.getElementById(id);

function showToast(message, type = "error") {
  const container = $("toast-container");
  if (!container) return;
  const toast = document.createElement("div");
  toast.className = `toast ${type === "success" ? "success" : ""}`;
  toast.innerHTML = `<span>${escapeHtml(message)}</span><button class="modal-close" aria-label="Close">&times;</button>`;
  toast.querySelector("button").addEventListener("click", () => toast.remove());
  container.appendChild(toast);
  setTimeout(() => { if (toast.isConnected) toast.remove(); }, 4000);
}

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function formatDate(iso) {
  if (!iso) return "-";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function formatSla(t) {
  if (["Resolved", "Rejected", "Cancelled"].includes(t.status)) return "-";
  if (t.remaining_hours === null || t.remaining_hours === undefined) return "-";
  if (t.remaining_hours < 0) return `Overdue by ${Math.abs(t.remaining_hours).toFixed(1)}h`;
  return `${t.remaining_hours.toFixed(1)}h left`;
}

function setBtnLoading(btn, loading) {
  if (!btn) return;
  btn.disabled = loading;
  const spinner = btn.querySelector(".spinner");
  if (spinner) spinner.hidden = !loading;
}

async function apiFetch(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (!(options.body instanceof FormData) && options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const res = await fetch(path, { ...options, headers, credentials: "same-origin" });
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
  if (!res.ok) {
    const msg = data?.detail || `Request failed (${res.status})`;
    if (res.status === 401 && PORTAL !== "login" && !path.startsWith("/auth/")) {
      window.location.href = "/";
    }
    throw new Error(msg);
  }
  return data;
}

function statusBadge(status) {
  const cls = {
    "Open": "status-open",
    "Assigned": "status-assigned",
    "In Progress": "status-in-progress",
    "Resolved": "status-resolved",
    "Rejected": "status-rejected",
    "Cancelled": "status-cancelled",
  }[status] || "status-open";
  return `<span class="badge ${cls}">${escapeHtml(status)}</span>`;
}

function priorityBadge(priority) {
  const cls = `priority-${(priority || "low").toLowerCase()}`;
  return `<span class="badge ${cls}">${escapeHtml(priority)}</span>`;
}

async function logout() {
  if (state.eventSource) { state.eventSource.close(); state.eventSource = null; }
  if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
  try { await apiFetch("/auth/logout", { method: "POST" }); } catch {}
  window.location.href = "/";
}

async function initSession() {
  try {
    const me = await apiFetch("/auth/me");
    if (PORTAL === "login") {
      window.location.href = me.redirect_url;
      return;
    }
    if (me.role !== PORTAL) {
      window.location.href = me.redirect_url;
      return;
    }
    state.user = me.user;
    $("user-role-pill").textContent = state.user.role;
    $("user-name-label").textContent = state.user.name;
    $("user-dept-label").textContent = state.user.department;

    const firstTab = document.querySelector("#nav-tabs .nav-item")?.dataset.tab || "dashboard";
    await switchTab(firstTab);
    await loadNotifications();
    startLiveUpdates();
  } catch {
    if (PORTAL !== "login") {
      window.location.href = "/";
    }
  }
}

function refreshActiveView(isPoll = false) {
  loadNotifications();
  if (PORTAL === "reporter") loadReporterTickets(isPoll);
  else if (PORTAL === "technician") loadTechnicianTickets();
  else if (PORTAL === "admin") {
    if (state.activeTab === "dashboard") loadAdminDashboard();
    else if (state.activeTab === "all-tickets") loadAdminTickets();
    else if (state.activeTab === "technicians") loadTechnicianPerf();
    else if (state.activeTab === "requests") loadPendingRequests();
  }
}

function startLiveUpdates() {
  if (state.pollTimer) clearInterval(state.pollTimer);
  // Polling fallback every 15s
  state.pollTimer = setInterval(() => refreshActiveView(true), 15000);

  if (typeof EventSource !== "undefined") {
    const connectSse = (sinceVer = null) => {
      try {
        const url = sinceVer !== null ? `/events?since=${sinceVer}` : "/events";
        const es = new EventSource(url);
        es.onmessage = (e) => {
          try {
            const msg = JSON.parse(e.data);
            if (msg.version !== undefined) state.lastEventVer = msg.version;
            if (msg.type === "update") refreshActiveView(true);
          } catch {}
        };
        es.onerror = () => {
          es.close();
          setTimeout(() => {
            if (state.user) connectSse(state.lastEventVer ?? null);
          }, 5000);
        };
        state.eventSource = es;
      } catch {}
    };
    connectSse();
  }
}

async function loadNotifications() {
  try {
    const res = await apiFetch("/notifications");
    const badge = $("notif-badge");
    if (badge) {
      badge.textContent = res.unread_count;
      badge.hidden = res.unread_count === 0;
    }
    const list = $("notif-list");
    if (list) {
      list.innerHTML = res.notifications.length
        ? res.notifications
            .map(
              (n) => `<div class="notif-item ${n.is_read ? "" : "unread"}" data-nid="${n.notification_id}" data-tid="${escapeHtml(n.ticket_id || "")}">
                <div>${escapeHtml(n.message)}</div>
                <div class="muted">${escapeHtml(formatDate(n.created_at))}</div>
              </div>`
            )
            .join("")
        : `<div class="empty-state">No notifications</div>`;
      list.querySelectorAll(".notif-item").forEach((el) => {
        el.addEventListener("click", async () => {
          await apiFetch(`/notifications/${el.dataset.nid}/read`, { method: "PATCH" });
          $("notif-dropdown").hidden = true;
          await loadNotifications();
          if (el.dataset.tid) openDetailDrawer(el.dataset.tid);
        });
      });
    }
  } catch {}
}

async function switchTab(tabId) {
  state.activeTab = tabId;
  document.querySelectorAll("#nav-tabs .nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabId);
  });
  $("sidebar")?.classList.remove("open");

  const activeBtn = document.querySelector(`#nav-tabs .nav-item[data-tab="${tabId}"]`);
  if (activeBtn && $("topbar-title")) {
    $("topbar-title").textContent = activeBtn.textContent;
  }

  if (PORTAL === "reporter") {
    $("view-dashboard").hidden = tabId !== "dashboard";
    $("view-new-complaint").hidden = tabId !== "new-complaint";
    $("view-my-complaints").hidden = tabId !== "my-complaints";
    if ($("view-profile")) $("view-profile").hidden = tabId !== "profile";
    if (tabId === "new-complaint") $("t-department").value = state.user.department || "";
    if (tabId === "profile") populateProfileForm();
    await loadReporterTickets(false);
  } else if (PORTAL === "technician") {
    if ($("view-tech-work")) $("view-tech-work").hidden = tabId === "profile";
    if ($("view-profile")) $("view-profile").hidden = tabId !== "profile";
    if (tabId === "profile") populateProfileForm();
    else {
      const titles = {
        "unassigned": "Unassigned Complaint Queue",
        "my-work": "My Assigned Complaints",
        "in-progress": "In Progress Work",
        "completed": "Completed Work",
        "dashboard": "Active Queue",
      };
      $("tech-heading").textContent = titles[tabId] || "Active Queue";
      await loadTechnicianTickets();
    }
  } else if (PORTAL === "admin") {
    ["dashboard", "all-tickets", "technicians", "requests", "users", "catalog", "reports", "audit", "profile"].forEach((id) => {
      const el = $(`view-${id}`);
      if (el) el.hidden = id !== tabId;
    });
    if (tabId === "dashboard") await loadAdminDashboard();
    else if (tabId === "all-tickets") { await loadTechnicians(); await loadAdminTickets(); }
    else if (tabId === "technicians") await loadTechnicianPerf();
    else if (tabId === "requests") await loadPendingRequests();
    else if (tabId === "users") await loadUsers();
    else if (tabId === "catalog") await loadCatalogAndSla();
    else if (tabId === "reports") await loadReports();
    else if (tabId === "audit") await loadAuditLogs();
    else if (tabId === "profile") populateProfileForm();
  }
}

function populateProfileForm() {
  if (!state.user) return;
  if ($("prof-name")) $("prof-name").value = state.user.name || "";
  if ($("prof-dept")) $("prof-dept").value = state.user.department || "";
  if ($("prof-year")) $("prof-year").value = state.user.year || "";
}

async function handleUnifiedLogin(username, password) {
  const btn = $("login-submit-btn");
  setBtnLoading(btn, true);
  try {
    const data = await apiFetch("/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    window.location.href = data.redirect_url;
  } catch (err) {
    showToast(err.message);
  } finally {
    setBtnLoading(btn, false);
  }
}

async function handleStudentRegister(e) {
  e.preventDefault();
  const pw = $("sr-password").value;
  const confirm = $("sr-confirm").value;
  if (pw !== confirm) {
    showToast("Passwords do not match");
    return;
  }
  const btn = $("sr-submit-btn");
  setBtnLoading(btn, true);
  try {
    const data = await apiFetch("/auth/register-student", {
      method: "POST",
      body: JSON.stringify({
        name: $("sr-name").value.trim(),
        username: $("sr-username").value.trim(),
        email: $("sr-email").value.trim(),
        department: $("sr-department").value.trim(),
        year: $("sr-year").value,
        password: pw,
        confirm_password: confirm,
      }),
    });
    window.location.href = data.redirect_url;
  } catch (err) {
    showToast(err.message);
  } finally {
    setBtnLoading(btn, false);
  }
}

// Reporter
let dupTimer = null;
async function checkDuplicates(location) {
  const trimmed = location.trim();
  if (!trimmed) { $("duplicate-warning-box").hidden = true; state.hasDuplicates = false; state.dupMatches = []; return; }
  try {
    const res = await apiFetch(`/tickets/duplicate-check?location=${encodeURIComponent(trimmed)}`);
    if (res.duplicate_warning && res.matches.length) {
      state.hasDuplicates = true;
      state.dupMatches = res.matches;
      $("dup-warning-msg").textContent = res.message;
      $("dup-matches-list").innerHTML = res.matches.map((m) => `<li><strong>${escapeHtml(m.ticket_id)}</strong>: ${escapeHtml(m.title)} (${escapeHtml(m.location)})</li>`).join("");
      $("duplicate-warning-box").hidden = false;
    } else {
      state.hasDuplicates = false; state.dupMatches = []; $("duplicate-warning-box").hidden = true;
    }
  } catch {}
}

function validatePhotoInput(file) {
  const errBox = $("photo-validation-error");
  if (!file) { if (errBox) errBox.hidden = true; return true; }
  if (!["image/jpeg", "image/png", "image/webp"].includes(file.type)) {
    errBox.textContent = "Invalid photo format. Allowed: jpg, jpeg, png, webp.";
    errBox.hidden = false;
    return false;
  }
  if (file.size > 3 * 1024 * 1024) {
    errBox.textContent = "Photo exceeds maximum size of 3MB.";
    errBox.hidden = false;
    return false;
  }
  errBox.hidden = true;
  return true;
}

function uploadPhotoWithProgress(ticketId, file) {
  return new Promise((resolve, reject) => {
    const wrap = $("upload-progress-wrap");
    const bar = $("upload-progress-bar");
    wrap.hidden = false;
    bar.style.width = "0%";
    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/tickets/${ticketId}/attachments`);
    xhr.withCredentials = true;
    xhr.upload.onprogress = (e) => { if (e.lengthComputable) bar.style.width = `${Math.round((e.loaded / e.total) * 100)}%`; };
    xhr.onload = () => {
      wrap.hidden = true;
      if (xhr.status >= 200 && xhr.status < 300) resolve(JSON.parse(xhr.responseText));
      else reject(new Error("Upload failed"));
    };
    xhr.onerror = () => { wrap.hidden = true; reject(new Error("Network error uploading photo")); };
    const fd = new FormData();
    fd.append("file", file);
    xhr.send(fd);
  });
}

async function submitNewTicket(forceAnyway = false) {
  if (state.hasDuplicates && !forceAnyway) {
    showToast("Possible duplicate open ticket(s) found. Click 'View existing' or 'Submit anyway'.");
    return;
  }
  const photoFile = $("t-photo").files?.[0] || null;
  if (!validatePhotoInput(photoFile)) return;

  const btn = $("submit-ticket-btn");
  setBtnLoading(btn, true);
  try {
    const created = await apiFetch("/tickets", {
      method: "POST",
      body: JSON.stringify({
        title: $("t-title").value.trim(),
        category: $("t-category").value,
        priority: $("t-priority").value,
        department: $("t-department").value.trim(),
        building: $("t-building")?.value.trim() || "",
        floor: $("t-floor")?.value.trim() || "",
        room: $("t-room")?.value.trim() || "",
        location: $("t-location").value.trim(),
        description: $("t-description").value.trim(),
      }),
    });
    if (photoFile) await uploadPhotoWithProgress(created.ticket_id, photoFile);
    $("new-ticket-form").reset();
    $("duplicate-warning-box").hidden = true;
    state.hasDuplicates = false;
    state.dupMatches = [];
    showToast(created.message || `Ticket ${created.ticket_id} created.`, "success");
    await switchTab("my-complaints");
  } catch (err) {
    showToast(err.message);
  } finally {
    setBtnLoading(btn, false);
  }
}

async function loadReporterTickets(isPoll = false) {
  const params = new URLSearchParams();
  if ($("rf-q")?.value.trim()) params.set("q", $("rf-q").value.trim());
  if ($("rf-status")?.value) params.set("status", $("rf-status").value);
  if ($("rf-priority")?.value) params.set("priority", $("rf-priority").value);
  if ($("rf-category")?.value.trim()) params.set("category", $("rf-category").value.trim());

  try {
    const allTickets = await apiFetch("/tickets");
    const hasPrev = Object.keys(state.lastStatuses).length > 0;
    allTickets.forEach((t) => {
      const prev = state.lastStatuses[t.ticket_id];
      if (isPoll && hasPrev && prev && prev !== t.status) showToast(`${t.ticket_id} is now ${t.status}`, "success");
      state.lastStatuses[t.ticket_id] = t.status;
    });

    const total = allTickets.length;
    const inProg = allTickets.filter((t) => t.status === "In Progress").length;
    const resolved = allTickets.filter((t) => t.status === "Resolved").length;
    const pending = allTickets.filter((t) => ["Open", "Assigned"].includes(t.status)).length;
    $("reporter-cards").innerHTML = `
      <div class="metric-card"><div class="metric-label">My Total</div><div class="metric-value">${total}</div></div>
      <div class="metric-card"><div class="metric-label">Pending</div><div class="metric-value">${pending}</div></div>
      <div class="metric-card"><div class="metric-label">In Progress</div><div class="metric-value">${inProg}</div></div>
      <div class="metric-card"><div class="metric-label">Resolved</div><div class="metric-value">${resolved}</div></div>
    `;

    const filtered = params.toString() ? await apiFetch(`/tickets?${params.toString()}`) : allTickets;
    const renderTable = (targetEl, list) => {
      if (!targetEl) return;
      if (!list.length) { targetEl.innerHTML = `<div class="empty-state">No complaints found.</div>`; return; }
      const table = document.createElement("table");
      table.className = "data-table";
      table.innerHTML = `<thead><tr><th>ID</th><th>Title</th><th>Category</th><th>Priority</th><th>Status</th><th>SLA</th><th>Technician</th><th>Actions</th></tr></thead><tbody></tbody>`;
      const tbody = table.querySelector("tbody");
      list.forEach((t) => {
        const tr = document.createElement("tr");
        tr.className = "ticket-row";
        tr.innerHTML = `
          <td><span class="ticket-id">${escapeHtml(t.ticket_id)}</span></td>
          <td><strong>${escapeHtml(t.title)}</strong><div class="muted">${escapeHtml(t.location)}</div></td>
          <td>${escapeHtml(t.category)}</td>
          <td>${priorityBadge(t.priority)}</td>
          <td>${statusBadge(t.status)}${t.overdue ? '<span class="badge badge-overdue">OVERDUE</span>' : ""}</td>
          <td class="muted">${escapeHtml(formatSla(t))}</td>
          <td>${escapeHtml(t.technician_name || "Unassigned")}</td>
          <td class="row-actions"></td>
        `;
        tr.addEventListener("click", (e) => { if (!e.target.closest("button")) openDetailDrawer(t.ticket_id); });
        const act = tr.querySelector(".row-actions");
        if (t.status === "Open") {
          const editBtn = document.createElement("button");
          editBtn.className = "btn btn-outline btn-sm";
          editBtn.textContent = "Edit";
          editBtn.addEventListener("click", () => openEditModal(t));
          act.appendChild(editBtn);
        }
        if (t.status === "Open" || t.status === "Assigned") {
          const cancelBtn = document.createElement("button");
          cancelBtn.className = "btn btn-outline btn-sm";
          cancelBtn.textContent = "Cancel";
          cancelBtn.addEventListener("click", () =>
            openConfirmModal("Cancel Complaint", `Are you sure you want to cancel ${t.ticket_id}?`, async () => {
              await apiFetch(`/tickets/${t.ticket_id}/status`, { method: "PATCH", body: JSON.stringify({ new_status: "Cancelled", note: "Cancelled by reporter" }) });
              showToast(`Ticket ${t.ticket_id} cancelled.`, "success");
              await loadReporterTickets(false);
            })
          );
          act.appendChild(cancelBtn);
        }
        if (!act.children.length) {
          const vBtn = document.createElement("button");
          vBtn.className = "btn btn-outline btn-sm";
          vBtn.textContent = "View";
          vBtn.addEventListener("click", () => openDetailDrawer(t.ticket_id));
          act.appendChild(vBtn);
        }
        tbody.appendChild(tr);
      });
      targetEl.innerHTML = "";
      targetEl.appendChild(table);
    };

    renderTable($("reporter-recent-wrap"), allTickets.slice(0, 5));
    renderTable($("tickets-table-wrap"), filtered);
  } catch (err) {
    if (!isPoll) showToast(err.message);
  }
}

function openEditModal(t) {
  $("edit-ticket-id").value = t.ticket_id;
  $("edit-title").value = t.title;
  $("edit-priority").value = t.priority;
  $("edit-location").value = t.location;
  $("edit-description").value = t.description;
  $("edit-modal").hidden = false;
}

// Technician
async function loadTechnicianTickets() {
  const wrap = $("tech-tickets-wrap");
  const params = new URLSearchParams();
  if ($("tf-q")?.value.trim()) params.set("q", $("tf-q").value.trim());
  if ($("tf-priority")?.value) params.set("priority", $("tf-priority").value);
  if ($("tf-category")?.value.trim()) params.set("category", $("tf-category").value.trim());

  try {
    const allTickets = await apiFetch("/tickets");
    const assigned = allTickets.filter((t) => t.status === "Assigned").length;
    const inProg = allTickets.filter((t) => t.status === "In Progress").length;
    const done = allTickets.filter((t) => t.status === "Resolved").length;
    const overdue = allTickets.filter((t) => t.overdue).length;
    $("tech-cards").innerHTML = `
      <div class="metric-card"><div class="metric-label">Total Assigned</div><div class="metric-value">${allTickets.length}</div></div>
      <div class="metric-card"><div class="metric-label">New Assignments</div><div class="metric-value">${assigned}</div></div>
      <div class="metric-card"><div class="metric-label">In Progress</div><div class="metric-value">${inProg}</div></div>
      <div class="metric-card"><div class="metric-label">Completed</div><div class="metric-value">${done}</div></div>
      <div class="metric-card"><div class="metric-label">Overdue</div><div class="metric-value">${overdue}</div></div>
    `;

    const tickets = state.activeTab === "unassigned"
      ? await apiFetch("/tickets/unassigned")
      : (params.toString() ? await apiFetch(`/tickets?${params.toString()}`) : allTickets);
    const filtered = state.activeTab === "unassigned"
      ? tickets
      : state.activeTab === "completed"
      ? tickets.filter((t) => t.status === "Resolved")
      : state.activeTab === "in-progress"
      ? tickets.filter((t) => t.status === "In Progress")
      : tickets.filter((t) => ["Assigned", "In Progress"].includes(t.status));

    if (!filtered.length) { wrap.innerHTML = `<div class="empty-state">No tickets in this view.</div>`; return; }

    wrap.innerHTML = "";
    filtered.forEach((t) => {
      const card = document.createElement("div");
      card.className = "work-card";
      card.innerHTML = `
        <div class="row-actions">
          <span class="ticket-id">${escapeHtml(t.ticket_id)}</span>
          ${statusBadge(t.status)}
          ${priorityBadge(t.priority)}
          ${t.overdue ? '<span class="badge badge-overdue">OVERDUE</span>' : ""}
        </div>
        <strong>${escapeHtml(t.title)}</strong>
        <div class="muted">${escapeHtml(t.description)}</div>
        <div class="muted"><strong>Reporter:</strong> ${escapeHtml(t.reporter_name)} (${escapeHtml(t.reporter_department || "")})</div>
        <div class="muted"><strong>Location:</strong> ${escapeHtml(t.location)} &bull; <strong>SLA:</strong> ${escapeHtml(formatSla(t))}</div>
        <div class="row-actions" style="margin-top:auto" id="tech-act-${escapeHtml(t.ticket_id)}"></div>
      `;
      const act = card.querySelector(`#tech-act-${CSS.escape(t.ticket_id)}`);
      const detailBtn = document.createElement("button");
      detailBtn.className = "btn btn-outline btn-sm";
      detailBtn.textContent = "Details & History";
      detailBtn.addEventListener("click", () => openDetailDrawer(t.ticket_id));
      act.appendChild(detailBtn);

      if (t.status === "Assigned") {
        const startBtn = document.createElement("button");
        startBtn.className = "btn btn-primary btn-sm";
        startBtn.textContent = "Start Work";
        startBtn.addEventListener("click", () => transitionStatus(t.ticket_id, "In Progress", "Started work"));
        act.appendChild(startBtn);
      } else if (t.status === "In Progress") {
        const noteBtn = document.createElement("button");
        noteBtn.className = "btn btn-outline btn-sm";
        noteBtn.textContent = "Add Progress Note";
        noteBtn.addEventListener("click", () =>
          openNoteModal("Add Progress Note", `Log a progress update for ${t.ticket_id}.`, async (note) => {
            await apiFetch(`/tickets/${t.ticket_id}/notes`, { method: "POST", body: JSON.stringify({ note }) });
            showToast("Progress note added.", "success");
            await loadTechnicianTickets();
          })
        );
        const doneBtn = document.createElement("button");
        doneBtn.className = "btn btn-primary btn-sm";
        doneBtn.textContent = "Mark Done";
        doneBtn.addEventListener("click", () =>
          openNoteModal("Complete Ticket", `Provide a mandatory resolution note for ${t.ticket_id}.`, (note) =>
            transitionStatus(t.ticket_id, "Resolved", note)
          )
        );
        act.appendChild(noteBtn);
        act.appendChild(doneBtn);
      }
      wrap.appendChild(card);
    });
  } catch (err) {
    showToast(err.message);
  }
}

// Admin
async function loadAdminDashboard() {
  try {
    const [m, perf, tickets] = await Promise.all([
      apiFetch("/dashboard/metrics"),
      apiFetch("/dashboard/technician-performance"),
      apiFetch("/tickets?sort_by=priority"),
    ]);

    $("metrics-cards").innerHTML = `
      <div class="metric-card"><div class="metric-label">Total Tickets</div><div class="metric-value">${m.total_count}</div></div>
      <div class="metric-card"><div class="metric-label">Open</div><div class="metric-value">${m.open_status_count}</div></div>
      <div class="metric-card"><div class="metric-label">Assigned</div><div class="metric-value">${m.assigned_count}</div></div>
      <div class="metric-card"><div class="metric-label">In Progress</div><div class="metric-value">${m.in_progress_count}</div></div>
      <div class="metric-card"><div class="metric-label">Resolved</div><div class="metric-value">${m.resolved_count}</div></div>
      <div class="metric-card"><div class="metric-label">Rejected</div><div class="metric-value">${m.rejected_count}</div></div>
      <div class="metric-card"><div class="metric-label">Unassigned</div><div class="metric-value">${m.unassigned_count}</div></div>
      <div class="metric-card"><div class="metric-label">Overdue</div><div class="metric-value">${m.overdue_count}</div></div>
      <div class="metric-card"><div class="metric-label">Avg Resolution</div><div class="metric-value">${m.avg_resolution_hours !== null ? m.avg_resolution_hours + "h" : "N/A"}</div></div>
      <div class="metric-card"><div class="metric-label">SLA Compliance</div><div class="metric-value">${m.sla_compliance_pct !== null && m.sla_compliance_pct !== undefined ? m.sla_compliance_pct + "%" : "N/A"}</div></div>
    `;

    const totalOpenSolved = Math.max(1, m.pending_count + m.solved_count);
    const openPct = Math.round((m.pending_count / totalOpenSolved) * 100);
    const barChart = (title, obj) => {
      const entries = Object.entries(obj || {});
      const maxVal = Math.max(1, ...entries.map(([, v]) => v));
      return `<div class="chart-card"><h4>${title}</h4><div class="bar-chart">${
        entries.length
          ? entries.map(([k, v]) => `<div class="bar-row"><span>${escapeHtml(k)}</span><div class="bar-track"><div class="bar-fill" style="width:${(v / maxVal) * 100}%"></div></div><strong>${v}</strong></div>`).join("")
          : '<span class="muted">No data</span>'
      }</div></div>`;
    };
    const techBars = perf.map((p) => {
      const tot = Math.max(1, p.assigned_count + p.in_progress_count + p.solved_count);
      return `<div class="bar-row"><span>${escapeHtml(p.name)}</span><div class="bar-track"><div class="bar-fill" style="width:${(p.solved_count / tot) * 100}%"></div></div><strong>${p.solved_count}/${tot}</strong></div>`;
    }).join("");

    $("admin-charts-grid").innerHTML = `
      <div class="chart-card">
        <h4>Open / Active vs Resolved</h4>
        <div class="doughnut-wrap">
          <div class="doughnut-ring" style="background: conic-gradient(var(--warning) 0% ${openPct}%, var(--primary) ${openPct}% 100%)">
            <div class="doughnut-hole">${m.resolved_count}/${m.total_count}</div>
          </div>
          <div class="stack">
            <span><strong>Active:</strong> ${m.pending_count}</span>
            <span><strong>Resolved:</strong> ${m.resolved_count}</span>
          </div>
        </div>
      </div>
      ${barChart("By Category", m.by_category)}
      ${barChart("By Priority", m.by_priority)}
      ${barChart("By Department", m.by_department)}
      <div class="chart-card"><h4>Technician Performance (Solved)</h4><div class="bar-chart">${techBars || '<span class="muted">No technicians</span>'}</div></div>
    `;

    const pending = tickets.filter((t) => ["Open", "Assigned", "In Progress"].includes(t.status));
    $("pending-problems-wrap").innerHTML = pending.length
      ? `<table class="data-table"><thead><tr><th>ID</th><th>Title</th><th>Priority</th><th>Status</th><th>SLA</th><th>Location</th></tr></thead><tbody>
          ${pending.map((t) => `<tr class="ticket-row" data-id="${escapeHtml(t.ticket_id)}">
            <td><span class="ticket-id">${escapeHtml(t.ticket_id)}</span></td>
            <td>${escapeHtml(t.title)}</td>
            <td>${priorityBadge(t.priority)}</td>
            <td>${statusBadge(t.status)}${t.overdue ? '<span class="badge badge-overdue">OVERDUE</span>' : ""}</td>
            <td class="muted">${escapeHtml(formatSla(t))}</td>
            <td>${escapeHtml(t.location)}</td>
          </tr>`).join("")}
        </tbody></table>`
      : `<div class="empty-state">No pending issues!</div>`;
    $("pending-problems-wrap").querySelectorAll(".ticket-row").forEach((tr) => tr.addEventListener("click", () => openDetailDrawer(tr.dataset.id)));
  } catch (err) {
    showToast(err.message);
  }
}

async function loadTechnicians() {
  try { state.technicians = await apiFetch("/technicians"); } catch (err) { showToast(err.message); }
}

async function loadAdminTickets() {
  const wrap = $("tickets-table-wrap");
  const params = new URLSearchParams();
  if ($("f-q")?.value.trim()) params.set("q", $("f-q").value.trim());
  if ($("f-status")?.value) params.set("status", $("f-status").value);
  if ($("f-priority")?.value) params.set("priority", $("f-priority").value);
  if ($("f-category")?.value.trim()) params.set("category", $("f-category").value.trim());
  if ($("f-department")?.value.trim()) params.set("department", $("f-department").value.trim());
  if ($("f-sort")?.value) params.set("sort_by", $("f-sort").value);
  if ($("f-date-from")?.value) params.set("date_from", $("f-date-from").value);
  if ($("f-date-to")?.value) params.set("date_to", $("f-date-to").value);
  if ($("f-overdue")?.checked) params.set("overdue_only", "true");

  try {
    const tickets = await apiFetch(`/tickets?${params.toString()}`);
    if (!tickets.length) { wrap.innerHTML = `<div class="empty-state">No tickets match the filters.</div>`; return; }
    const table = document.createElement("table");
    table.className = "data-table";
    table.innerHTML = `<thead><tr><th>ID</th><th>Title</th><th>Priority</th><th>Status</th><th>SLA</th><th>Technician</th><th>Actions</th></tr></thead><tbody></tbody>`;
    const tbody = table.querySelector("tbody");
    tickets.forEach((t) => {
      const tr = document.createElement("tr");
      tr.className = "ticket-row";
      tr.innerHTML = `
        <td><span class="ticket-id">${escapeHtml(t.ticket_id)}</span></td>
        <td><strong>${escapeHtml(t.title)}</strong><div class="muted">${escapeHtml(t.category)} &bull; ${escapeHtml(t.location)}</div></td>
        <td>${priorityBadge(t.priority)}</td>
        <td>${statusBadge(t.status)}${t.overdue ? '<span class="badge badge-overdue">OVERDUE</span>' : ""}</td>
        <td class="muted">${escapeHtml(formatSla(t))}</td>
        <td>${escapeHtml(t.technician_name || "Unassigned")}</td>
        <td class="actions-cell"></td>
      `;
      tr.addEventListener("click", (e) => { if (!e.target.closest("button, select")) openDetailDrawer(t.ticket_id); });
      const cell = tr.querySelector(".actions-cell");
      const wrapAct = document.createElement("div");
      wrapAct.className = "row-actions";

      if (t.status === "Open") {
        const sel = document.createElement("select");
        sel.innerHTML = `<option value="">Assign tech...</option>` +
          state.technicians.map((tech) => `<option value="${tech.user_id}">${escapeHtml(tech.name)} (${tech.active_count} active)</option>`).join("");
        const btn = document.createElement("button");
        btn.className = "btn btn-primary btn-sm";
        btn.textContent = "Assign";
        btn.addEventListener("click", async () => {
          if (!sel.value) return showToast("Select a technician first.");
          try {
            await apiFetch(`/tickets/${t.ticket_id}/assign`, { method: "PATCH", body: JSON.stringify({ technician_id: Number(sel.value) }) });
            showToast(`Assigned ${t.ticket_id}.`, "success");
            await loadTechnicians();
            await loadAdminTickets();
          } catch (err) { showToast(err.message); }
        });
        wrapAct.appendChild(sel);
        wrapAct.appendChild(btn);
      }
      if (t.status === "Assigned" || t.status === "In Progress") {
        const sel = document.createElement("select");
        sel.innerHTML = `<option value="">Reassign...</option>` +
          state.technicians.map((tech) => `<option value="${tech.user_id}">${escapeHtml(tech.name)}</option>`).join("");
        const reBtn = document.createElement("button");
        reBtn.className = "btn btn-outline btn-sm";
        reBtn.textContent = "Reassign";
        reBtn.addEventListener("click", async () => {
          if (!sel.value) return showToast("Select a technician.");
          try {
            await apiFetch(`/tickets/${t.ticket_id}/reassign`, { method: "PATCH", body: JSON.stringify({ technician_id: Number(sel.value) }) });
            showToast(`Reassigned ${t.ticket_id}.`, "success");
            await loadTechnicians();
            await loadAdminTickets();
          } catch (err) { showToast(err.message); }
        });
        const retBtn = document.createElement("button");
        retBtn.className = "btn btn-warning btn-sm";
        retBtn.textContent = "Return to Open";
        retBtn.addEventListener("click", () =>
          openNoteModal("Return to Open", `Reason for returning ${t.ticket_id} to Open:`, (note) => transitionStatus(t.ticket_id, "Open", note))
        );
        wrapAct.appendChild(sel);
        wrapAct.appendChild(reBtn);
        wrapAct.appendChild(retBtn);
      }
      if (["Open", "Assigned", "In Progress"].includes(t.status)) {
        const rejBtn = document.createElement("button");
        rejBtn.className = "btn btn-danger btn-sm";
        rejBtn.textContent = "Reject";
        rejBtn.addEventListener("click", () =>
          openNoteModal("Reject Ticket", `Reason for rejecting ${t.ticket_id}:`, (note) => transitionStatus(t.ticket_id, "Rejected", note))
        );
        wrapAct.appendChild(rejBtn);
      }
      cell.appendChild(wrapAct);
      tbody.appendChild(tr);
    });
    wrap.innerHTML = "";
    wrap.appendChild(table);
  } catch (err) {
    showToast(err.message);
  }
}

async function loadTechnicianPerf() {
  try {
    const perf = await apiFetch("/dashboard/technician-performance");
    $("tech-perf-wrap").innerHTML = `
      <table class="data-table">
        <thead><tr><th>Technician</th><th>Dept</th><th>Assigned</th><th>In Progress</th><th>Solved</th><th>Solved %</th><th>Avg Hrs</th><th>Current Tickets</th></tr></thead>
        <tbody>
          ${perf.map((p) => `<tr>
            <td><strong>${escapeHtml(p.name)}</strong><div class="muted">@${escapeHtml(p.username)}</div></td>
            <td>${escapeHtml(p.department)}</td>
            <td>${p.assigned_count}</td>
            <td>${p.in_progress_count}</td>
            <td>${p.solved_count}</td>
            <td>${p.solved_pct}%</td>
            <td>${p.avg_resolution_hours ?? "N/A"}</td>
            <td>${p.current_tickets.map((t) => `${escapeHtml(t.ticket_id)} (${escapeHtml(t.status)})`).join(", ") || "-"}</td>
          </tr>`).join("")}
        </tbody>
      </table>
    `;
  } catch (err) { showToast(err.message); }
}

async function loadPendingRequests() {
  const wrap = $("requests-wrap");
  try {
    const reqs = await apiFetch("/users/pending-technicians");
    if (!reqs.length) { wrap.innerHTML = `<div class="empty-state">No pending technician requests.</div>`; return; }
    const table = document.createElement("table");
    table.className = "data-table";
    table.innerHTML = `<thead><tr><th>Name</th><th>Username</th><th>Email</th><th>Department</th><th>Actions</th></tr></thead><tbody></tbody>`;
    const tbody = table.querySelector("tbody");
    reqs.forEach((u) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${escapeHtml(u.name)}</td><td>@${escapeHtml(u.username)}</td><td>${escapeHtml(u.email)}</td><td>${escapeHtml(u.department)}</td><td class="row-actions"></td>`;
      const act = tr.querySelector(".row-actions");
      const appBtn = document.createElement("button");
      appBtn.className = "btn btn-primary btn-sm";
      appBtn.textContent = "Approve";
      appBtn.addEventListener("click", async () => {
        await apiFetch(`/users/${u.user_id}/approve`, { method: "PATCH" });
        showToast(`Approved ${u.name}`, "success");
        await loadPendingRequests();
      });
      const rejBtn = document.createElement("button");
      rejBtn.className = "btn btn-danger btn-sm";
      rejBtn.textContent = "Reject";
      rejBtn.addEventListener("click", () =>
        openConfirmModal("Reject Request", `Reject and remove pending technician ${u.name}?`, async () => {
          await apiFetch(`/users/${u.user_id}/reject`, { method: "PATCH" });
          showToast(`Rejected ${u.name}`, "success");
          await loadPendingRequests();
        })
      );
      act.appendChild(appBtn);
      act.appendChild(rejBtn);
      tbody.appendChild(tr);
    });
    wrap.innerHTML = "";
    wrap.appendChild(table);
  } catch (err) { showToast(err.message); }
}

async function loadUsers() {
  try {
    const users = await apiFetch("/users");
    const tbody = $("users-tbody");
    tbody.innerHTML = "";
    users.forEach((u) => {
      const tr = document.createElement("tr");
      tr.innerHTML = `
        <td>${u.user_id}</td>
        <td>${escapeHtml(u.name)}</td>
        <td>@${escapeHtml(u.username)}</td>
        <td>${escapeHtml(u.email)}</td>
        <td><span class="role-pill">${escapeHtml(u.role)}</span></td>
        <td>${escapeHtml(u.department)}</td>
        <td>${u.approved ? (u.is_active ? "Active" : "Deactivated") : "Pending"}</td>
        <td class="row-actions"></td>
      `;
      const act = tr.querySelector(".row-actions");
      if (u.user_id !== state.user.user_id) {
        if (u.approved) {
          const btn = document.createElement("button");
          btn.className = "btn btn-outline btn-sm";
          btn.textContent = u.is_active ? "Deactivate" : "Activate";
          btn.addEventListener("click", async () => {
            await apiFetch(`/users/${u.user_id}/${u.is_active ? "deactivate" : "activate"}`, { method: "PATCH" });
            showToast(`User ${u.name} ${u.is_active ? "deactivated" : "activated"}.`, "success");
            await loadUsers();
          });
          act.appendChild(btn);
        }
        const resetBtn = document.createElement("button");
        resetBtn.className = "btn btn-outline btn-sm";
        resetBtn.textContent = "Reset Password";
        resetBtn.addEventListener("click", () =>
          openNoteModal("Reset User Password", `Enter new password (6+ chars) for ${u.name} (@${u.username}):`, async (newPw) => {
            await apiFetch(`/users/${u.user_id}/reset-password`, { method: "POST", body: JSON.stringify({ new_password: newPw }) });
            showToast(`Password reset for ${u.name}.`, "success");
          })
        );
        act.appendChild(resetBtn);
      }
      tbody.appendChild(tr);
    });
  } catch (err) { showToast(err.message); }
}

async function loadCatalogAndSla() {
  try {
    const [sla, cats, depts, locs] = await Promise.all([
      apiFetch("/sla"),
      apiFetch("/categories"),
      apiFetch("/departments"),
      apiFetch("/locations"),
    ]);
    const slaEl = $("sla-list");
    slaEl.innerHTML = "";
    sla.forEach((s) => {
      const row = document.createElement("div");
      row.className = "row-actions";
      row.innerHTML = `<strong style="width:70px">${escapeHtml(s.priority)}</strong><input type="number" step="0.5" min="0.5" value="${s.target_hours}" style="width:90px" /><button type="button" class="btn btn-outline btn-sm">Save</button>`;
      row.querySelector("button").addEventListener("click", async () => {
        const val = Number(row.querySelector("input").value);
        await apiFetch(`/sla/${s.priority}`, { method: "PATCH", body: JSON.stringify({ target_hours: val }) });
        showToast(`Updated ${s.priority} SLA to ${val}h`, "success");
      });
      slaEl.appendChild(row);
    });
    $("cat-list").innerHTML = cats.map((c) => `<span class="badge status-open" style="margin:2px">${escapeHtml(c.name)}</span>`).join("");
    $("dept-list").innerHTML = depts.map((d) => `<span class="badge status-open" style="margin:2px">${escapeHtml(d.name)}</span>`).join("");
    $("loc-list").innerHTML = locs.map((l) => `<div>${escapeHtml(l.label)} (${escapeHtml(l.department)})</div>`).join("");
  } catch (err) { showToast(err.message); }
}

async function loadReports() {
  try {
    const rep = await apiFetch("/reports/summary");
    $("reports-wrap").innerHTML = `
      <div class="admin-charts-grid">
        <div class="chart-card"><h4>Tickets Created Over Time</h4>${
          rep.tickets_over_time.map((d) => `<div class="row-actions"><span>${escapeHtml(d.day)}</span><strong>${d.count}</strong></div>`).join("") || '<span class="muted">No data</span>'
        }</div>
        <div class="chart-card"><h4>Resolution Summary</h4>
          <div>Total: <strong>${rep.metrics.total_count}</strong></div>
          <div>Resolved: <strong>${rep.metrics.resolved_count}</strong></div>
          <div>Overdue: <strong>${rep.metrics.overdue_count}</strong></div>
          <div>Avg Resolution: <strong>${rep.metrics.avg_resolution_hours ?? "N/A"} hrs</strong></div>
        </div>
      </div>
    `;
  } catch (err) { showToast(err.message); }
}

async function loadAuditLogs() {
  try {
    const logs = await apiFetch("/audit-logs");
    $("audit-wrap").innerHTML = logs.length
      ? `<table class="data-table"><thead><tr><th>Time</th><th>Actor</th><th>Action</th><th>Target</th><th>Details</th></tr></thead><tbody>
          ${logs.map((l) => `<tr><td class="muted">${escapeHtml(formatDate(l.created_at))}</td><td>${escapeHtml(l.actor_name)}</td><td>${escapeHtml(l.action)}</td><td>${escapeHtml(l.target_type)}:${escapeHtml(l.target_id)}</td><td>${escapeHtml(l.details)}</td></tr>`).join("")}
        </tbody></table>`
      : `<div class="empty-state">No administrative actions logged yet.</div>`;
  } catch (err) { showToast(err.message); }
}

async function transitionStatus(ticketId, newStatus, note) {
  try {
    await apiFetch(`/tickets/${ticketId}/status`, {
      method: "PATCH",
      body: JSON.stringify({ new_status: newStatus, note }),
    });
    showToast(`Ticket ${ticketId} updated to ${newStatus}.`, "success");
    if (PORTAL === "technician") await loadTechnicianTickets();
    else if (PORTAL === "admin") { await loadTechnicians(); await loadAdminTickets(); }
  } catch (err) {
    showToast(err.message);
  }
}

async function openDetailDrawer(ticketId) {
  try {
    const t = await apiFetch(`/tickets/${ticketId}`);
    $("detail-title").textContent = `${t.ticket_id} — ${t.title}`;
    const overdueHtml = t.overdue ? `<span class="badge badge-overdue">OVERDUE</span>` : "";
    const resolutionHtml = t.resolution
      ? `<div class="resolution-box"><strong>Resolution Note</strong> (by ${escapeHtml(t.resolution.technician_name)} on ${escapeHtml(formatDate(t.resolution.resolved_at))}):<p>${escapeHtml(t.resolution.resolution_note)}</p></div>`
      : "";
    const historyHtml = (t.history || [])
      .map((h) => `<div class="timeline-item"><strong>${escapeHtml(h.old_status || "New")} &rarr; ${escapeHtml(h.new_status)}</strong><div class="muted">by ${escapeHtml(h.changed_by_name)} (${escapeHtml(h.changed_by_role)}) at ${escapeHtml(formatDate(h.changed_at))}</div><div>${escapeHtml(h.note || "")}</div></div>`)
      .join("");
    const attachmentsHtml = (t.attachments || []).length
      ? t.attachments.map((a) => `<div class="attachment-item" data-file="${escapeHtml(a.file_name)}"><span class="muted">${escapeHtml(a.file_name)}</span></div>`).join("")
      : `<div class="muted">No attachments</div>`;

    $("detail-body").innerHTML = `
      <div class="stack">
        <div class="row-actions">${statusBadge(t.status)} ${priorityBadge(t.priority)} ${overdueHtml}</div>
        <p>${escapeHtml(t.description)}</p>
        <div class="muted">
          <div><strong>Category:</strong> ${escapeHtml(t.category)} &bull; <strong>Department:</strong> ${escapeHtml(t.department)}</div>
          <div><strong>Location:</strong> ${escapeHtml(t.location)} ${t.building ? `(${escapeHtml(t.building)} ${escapeHtml(t.room)})` : ""}</div>
          <div><strong>SLA:</strong> ${escapeHtml(formatSla(t))} (Due: ${escapeHtml(formatDate(t.sla_due_at))})</div>
          <div><strong>Reporter:</strong> ${escapeHtml(t.reporter_name)} (${escapeHtml(t.reporter_email || "")})</div>
          <div><strong>Technician:</strong> ${escapeHtml(t.technician_name || "Unassigned")} ${t.technician_email ? `(${escapeHtml(t.technician_email)})` : ""}</div>
        </div>
        ${resolutionHtml}
        <div><h4>History &amp; Progress Notes</h4><div class="timeline"><div class="timeline-line"></div>${historyHtml}</div></div>
        <div><h4>Attachments</h4><div id="drawer-attachments">${attachmentsHtml}</div></div>
      </div>
    `;
    $("detail-drawer").hidden = false;

    document.querySelectorAll("#drawer-attachments .attachment-item").forEach(async (el) => {
      try {
        const res = await fetch(`/uploads/${encodeURIComponent(el.dataset.file)}`, { credentials: "same-origin" });
        if (res.ok) {
          const img = document.createElement("img");
          img.src = URL.createObjectURL(await res.blob());
          img.alt = el.dataset.file;
          img.className = "attachment-thumb";
          el.appendChild(img);
        }
      } catch {}
    });
  } catch (err) {
    showToast(err.message);
  }
}

function openNoteModal(title, desc, onSubmit) {
  $("note-modal-title").textContent = title;
  $("note-modal-desc").textContent = desc;
  $("note-modal-input").value = "";
  state.noteModalCallback = onSubmit;
  $("note-modal").hidden = false;
}

function openConfirmModal(title, msg, onConfirm) {
  $("confirm-title").textContent = title;
  $("confirm-message").textContent = msg;
  state.confirmCallback = onConfirm;
  $("confirm-modal").hidden = false;
}

document.addEventListener("DOMContentLoaded", () => {
  $("logout-btn")?.addEventListener("click", logout);
  $("mobile-menu-btn")?.addEventListener("click", () => $("sidebar")?.classList.toggle("open"));

  $("notif-btn")?.addEventListener("click", (e) => {
    e.stopPropagation();
    $("notif-dropdown").hidden = !$("notif-dropdown").hidden;
  });
  $("notif-read-all")?.addEventListener("click", async () => {
    await apiFetch("/notifications/read-all", { method: "POST" });
    await loadNotifications();
  });
  document.addEventListener("click", (e) => {
    if ($("notif-dropdown") && !e.target.closest(".notif-wrap")) $("notif-dropdown").hidden = true;
  });

  document.querySelectorAll("#nav-tabs .nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  $("go-new-complaint-btn")?.addEventListener("click", () => switchTab("new-complaint"));

  $("unified-login-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    handleUnifiedLogin($("login-username").value, $("login-password").value);
  });
  $("toggle-pw-btn")?.addEventListener("click", () => {
    const inp = $("login-password");
    const isPw = inp.type === "password";
    inp.type = isPw ? "text" : "password";
    $("toggle-pw-btn").textContent = isPw ? "Hide" : "Show";
  });
  $("open-student-signup")?.addEventListener("click", () => {
    $("unified-login-form").hidden = true;
    $("student-register-form").hidden = false;
  });
  $("back-to-login")?.addEventListener("click", () => {
    $("student-register-form").hidden = true;
    $("unified-login-form").hidden = false;
  });
  $("open-forgot-pw")?.addEventListener("click", () => {
    $("forgot-modal").hidden = false;
  });
  $("student-register-form")?.addEventListener("submit", handleStudentRegister);

  $("t-location")?.addEventListener("input", (e) => {
    clearTimeout(dupTimer);
    dupTimer = setTimeout(() => checkDuplicates(e.target.value), 300);
  });
  $("t-photo")?.addEventListener("change", (e) => validatePhotoInput(e.target.files?.[0] || null));
  $("view-existing-btn")?.addEventListener("click", () => {
    if (state.dupMatches.length) openDetailDrawer(state.dupMatches[0].ticket_id);
  });
  $("new-ticket-form")?.addEventListener("submit", (e) => { e.preventDefault(); submitNewTicket(false); });
  $("submit-anyway-btn")?.addEventListener("click", () => submitNewTicket(true));

  $("edit-ticket-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const tid = $("edit-ticket-id").value;
    try {
      await apiFetch(`/tickets/${tid}`, {
        method: "PATCH",
        body: JSON.stringify({
          title: $("edit-title").value.trim(),
          priority: $("edit-priority").value,
          location: $("edit-location").value.trim(),
          description: $("edit-description").value.trim(),
        }),
      });
      $("edit-modal").hidden = true;
      showToast(`Ticket ${tid} updated.`, "success");
      await loadReporterTickets(false);
    } catch (err) { showToast(err.message); }
  });

  ["rf-q", "rf-status", "rf-priority", "rf-category"].forEach((id) => {
    $(id)?.addEventListener("input", () => loadReporterTickets(false));
    $(id)?.addEventListener("change", () => loadReporterTickets(false));
  });
  ["tf-q", "tf-priority", "tf-category"].forEach((id) => {
    $(id)?.addEventListener("input", loadTechnicianTickets);
    $(id)?.addEventListener("change", loadTechnicianTickets);
  });
  ["f-q", "f-status", "f-priority", "f-category", "f-department", "f-sort", "f-date-from", "f-date-to", "f-overdue"].forEach((id) => {
    $(id)?.addEventListener("input", loadAdminTickets);
    $(id)?.addEventListener("change", loadAdminTickets);
  });
  $("clear-filters-btn")?.addEventListener("click", () => {
    ["f-q", "f-status", "f-priority", "f-category", "f-department", "f-date-from", "f-date-to"].forEach((id) => { if ($(id)) $(id).value = ""; });
    if ($("f-overdue")) $("f-overdue").checked = false;
    if ($("f-sort")) $("f-sort").value = "newest";
    loadAdminTickets();
  });

  $("refresh-tickets-btn")?.addEventListener("click", () => {
    if (PORTAL === "reporter") loadReporterTickets(false);
    else if (PORTAL === "technician") loadTechnicianTickets();
    else if (PORTAL === "admin") loadAdminTickets();
  });
  $("refresh-metrics-btn")?.addEventListener("click", loadAdminDashboard);
  $("refresh-tech-perf-btn")?.addEventListener("click", loadTechnicianPerf);
  $("refresh-requests-btn")?.addEventListener("click", loadPendingRequests);
  $("refresh-audit-btn")?.addEventListener("click", loadAuditLogs);

  $("create-user-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await apiFetch("/users", {
        method: "POST",
        body: JSON.stringify({
          name: $("cu-name").value.trim(),
          email: $("cu-email").value.trim(),
          username: $("cu-username").value.trim(),
          password: $("cu-password").value,
          role: $("cu-role").value,
          department: $("cu-dept").value.trim() || "IT Support",
        }),
      });
      $("create-user-form").reset();
      showToast("User created.", "success");
      await loadUsers();
    } catch (err) { showToast(err.message); }
  });

  $("add-cat-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await apiFetch("/categories", { method: "POST", body: JSON.stringify({ name: $("cat-name").value.trim() }) });
      $("add-cat-form").reset();
      await loadCatalogAndSla();
    } catch (err) { showToast(err.message); }
  });
  $("add-dept-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await apiFetch("/departments", { method: "POST", body: JSON.stringify({ name: $("dept-name").value.trim(), code: $("dept-code").value.trim() }) });
      $("add-dept-form").reset();
      await loadCatalogAndSla();
    } catch (err) { showToast(err.message); }
  });
  $("add-loc-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await apiFetch("/locations", { method: "POST", body: JSON.stringify({ department: $("loc-dept").value.trim(), building: $("loc-bldg").value.trim(), room: $("loc-room").value.trim() }) });
      $("add-loc-form").reset();
      await loadCatalogAndSla();
    } catch (err) { showToast(err.message); }
  });

  $("export-csv-btn")?.addEventListener("click", async () => {
    try {
      const res = await fetch("/reports/export.csv", { credentials: "same-origin" });
      if (!res.ok) throw new Error("Export failed");
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "campusfix_report.csv";
      a.click();
      URL.revokeObjectURL(url);
      showToast("CSV exported.", "success");
    } catch (err) { showToast(err.message); }
  });

  $("tech-pdf-btn")?.addEventListener("click", async () => {
    try {
      const params = new URLSearchParams();
      if ($("tpdf-period")?.value) params.set("period", $("tpdf-period").value);
      if ($("tpdf-from")?.value) params.set("date_from", $("tpdf-from").value);
      if ($("tpdf-to")?.value) params.set("date_to", $("tpdf-to").value);
      if ($("tpdf-status")?.value) params.set("status", $("tpdf-status").value);
      const res = await fetch(`/reports/technician.pdf?${params.toString()}`, { credentials: "same-origin" });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || "PDF generation failed");
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "campusfix_technician_report.pdf";
      a.click();
      URL.revokeObjectURL(url);
      showToast("Technician PDF report downloaded.", "success");
    } catch (err) { showToast(err.message); }
  });

  $("admin-pdf-btn")?.addEventListener("click", async () => {
    try {
      const params = new URLSearchParams();
      const rtype = $("apdf-type")?.value || "complete";
      params.set("report_type", rtype);
      if ($("apdf-period")?.value) params.set("period", $("apdf-period").value);
      if ($("apdf-from")?.value) params.set("date_from", $("apdf-from").value);
      if ($("apdf-to")?.value) params.set("date_to", $("apdf-to").value);
      if ($("apdf-dept")?.value.trim()) params.set("department", $("apdf-dept").value.trim());
      if ($("apdf-cat")?.value.trim()) params.set("category", $("apdf-cat").value.trim());
      if ($("apdf-prio")?.value) params.set("priority", $("apdf-prio").value);
      if ($("apdf-status")?.value) params.set("status", $("apdf-status").value);
      const res = await fetch(`/reports/admin.pdf?${params.toString()}`, { credentials: "same-origin" });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        throw new Error(err.detail || "PDF generation failed");
      }
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `campusfix_${rtype}_report.pdf`;
      a.click();
      URL.revokeObjectURL(url);
      showToast("Admin PDF report downloaded.", "success");
    } catch (err) { showToast(err.message); }
  });

  $("profile-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const updated = await apiFetch("/auth/profile", {
        method: "PATCH",
        body: JSON.stringify({
          name: $("prof-name").value.trim(),
          department: $("prof-dept").value.trim(),
          year: $("prof-year")?.value.trim() || "",
        }),
      });
      state.user = updated;
      $("user-name-label").textContent = updated.name;
      $("user-dept-label").textContent = updated.department;
      showToast("Profile updated.", "success");
    } catch (err) { showToast(err.message); }
  });

  $("password-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await apiFetch("/auth/change-password", {
        method: "POST",
        body: JSON.stringify({
          current_password: $("pw-current").value,
          new_password: $("pw-new").value,
          confirm_password: $("pw-confirm").value,
        }),
      });
      $("password-form").reset();
      showToast("Password updated successfully.", "success");
    } catch (err) { showToast(err.message); }
  });

  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => { $(btn.dataset.close).hidden = true; });
  });
  $("note-modal-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const note = $("note-modal-input").value.trim();
    if (!note) return showToast("A note is required.");
    $("note-modal").hidden = true;
    if (state.noteModalCallback) await state.noteModalCallback(note);
  });
  $("confirm-ok-btn")?.addEventListener("click", async () => {
    $("confirm-modal").hidden = true;
    if (state.confirmCallback) await state.confirmCallback();
  });

  initSession();
});
