const API_BASE = window.location.protocol === "file:"
  ? "http://127.0.0.1:5000/api"
  : "/api";

const TOKEN_KEY = "examflow_session_token_v2";
const OFFLINE_KEY = "examflow_offline_demo_v2";
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;
const ALLOWED_EXTS = [".xlsx", ".xls", ".csv", ".tsv", ".txt", ".json"];
const PAGE_SIZE = 25;
const ROOMS_PER_PAGE = 6;

const state = {
  online: false,
  demoEnabled: true,
  token: null,
  user: null,
  students: [],
  halls: [],
  schedules: [],
  allocations: [],
  conflicts: [],
  logs: [],
  users: [],
  selectedScheduleId: null,
  studentsPage: 1,
  allocationsPage: 1,
  roomsPage: 1,
  branchColors: {},
  pendingUploadPayload: null,
  pendingColumnMap: null,
  lastAllocationResult: null,
};

function safeStorageGet(key) {
  try { return localStorage.getItem(key); } catch (_) { return null; }
}

function safeStorageSet(key, val) {
  try {
    localStorage.setItem(key, val);
    return true;
  } catch (_) {
    showAlert("Browser storage is full or blocked; changes cannot persist offline.", "warning");
    return false;
  }
}

function safeStorageRemove(key) {
  try { localStorage.removeItem(key); } catch (_) {}
}

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = String(text ?? "");
  return div.innerHTML;
}

function sanitizeCell(val) {
  const text = String(val ?? "");
  return /^[=+\-@\t\r]/.test(text.trimStart()) ? "'" + text : text;
}

function getBranchClass(branch) {
  const k = String(branch || "GENERAL").trim().toUpperCase();
  if (!(k in state.branchColors)) {
    state.branchColors[k] = `branch-${Object.keys(state.branchColors).length % 6}`;
  }
  return state.branchColors[k];
}

function showAlert(message, type = "success") {
  const el = document.getElementById("alert-banner");
  el.textContent = message;
  el.className = `alert alert-${type} no-print`;
  clearTimeout(showAlert._t);
  showAlert._t = setTimeout(() => el.classList.add("hidden"), 6000);
}

function showAuthAlert(message, type = "error") {
  const el = document.getElementById("auth-alert");
  el.textContent = message;
  el.className = `alert alert-${type}`;
}

function clearAuthAlert() {
  const el = document.getElementById("auth-alert");
  el.classList.add("hidden");
  el.textContent = "";
}

function withButtonLock(btn, asyncFn) {
  if (!btn || btn.disabled) return;
  const origText = btn.textContent;
  btn.disabled = true;
  btn.dataset.loading = "1";
  Promise.resolve()
    .then(asyncFn)
    .catch((err) => showAlert(err.message || "Operation failed.", "error"))
    .finally(() => {
      btn.disabled = false;
      delete btn.dataset.loading;
      if (btn.textContent === "Working...") btn.textContent = origText;
    });
}

/* ---------- Network Layer with Timeout ---------- */

async function apiRequest(path, options = {}, timeoutMs = 15000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (state.token) headers["Authorization"] = `Bearer ${state.token}`;

  try {
    const res = await fetch(`${API_BASE}${path}`, {
      ...options,
      headers,
      signal: controller.signal,
    });
    const text = await res.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch (_) { data = { error: "Unexpected non-JSON server response." }; }

    if (res.status === 401 && !path.startsWith("/auth/")) {
      handleSessionExpired();
      throw new Error(data.error || "Session expired. Please sign in again.");
    }
    if (!res.ok) {
      throw new Error(data.error || `Request failed (${res.status})`);
    }
    return data;
  } catch (err) {
    if (err.name === "AbortError") {
      throw new Error("Request timed out. Please retry.");
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

async function detectBackend() {
  const offlineBanner = document.getElementById("offline-banner");
  const demoBox = document.getElementById("demo-login-box");
  try {
    const health = await apiRequest("/health", {}, 4000);
    state.online = true;
    state.demoEnabled = Boolean(health.demo_enabled !== false);
    offlineBanner.classList.add("hidden");
  } catch (_) {
    state.online = false;
    state.demoEnabled = true;
    offlineBanner.classList.remove("hidden");
  }
  demoBox.classList.toggle("hidden", !state.demoEnabled);
}

/* ---------- Offline Fallback Store (Sample Data Only, No Real Passwords) ---------- */

function getOfflineStore() {
  const raw = safeStorageGet(OFFLINE_KEY);
  if (raw) {
    try { return JSON.parse(raw); } catch (_) {}
  }
  const initial = {
    students: [
      { id: "2026CSE001", name: "Aarav Sharma", branch: "CSE" },
      { id: "2026ECE002", name: "Diya Patel", branch: "ECE" },
      { id: "2026ME003", name: "Rohan Verma", branch: "ME" },
      { id: "2026CIVIL004", name: "Ananya Nair", branch: "CIVIL" },
    ],
    halls: [
      { id: 1, room_number: "Hall-101", rows: 4, columns: 5, total_capacity: 20, room_type: "Exam Hall", status: "available" },
      { id: 2, room_number: "Hall-102", rows: 4, columns: 5, total_capacity: 20, room_type: "Exam Hall", status: "available" },
    ],
    schedules: [
      { id: 1, exam_date: "2026-12-22", exam_time: "09:30 AM", duration_minutes: 180, subject: "Offline Demo Exam", branch: "All Branches", exam_type: "Theory", plan_outdated: 0, eligible_count: 4, seated_count: 0, overlapping_booked_hall_ids: [] },
    ],
    allocations: [],
    logs: [{ id: 1, type: "info", title: "Offline Demo Mode", message: "Running with sample browser data only.", actor: "System", created_at: new Date().toISOString() }],
    nextId: 10,
  };
  safeStorageSet(OFFLINE_KEY, JSON.stringify(initial));
  return initial;
}

function saveOfflineStore(store) {
  safeStorageSet(OFFLINE_KEY, JSON.stringify(store));
}

function allocateOffline(students, halls, antiCheating, avoidDiagonal) {
  const usable = halls.filter((h) => h.status !== "maintenance").sort((a, b) => a.room_number.localeCompare(b.room_number));
  const totalCap = usable.reduce((s, h) => s + h.rows * h.columns, 0);
  const groups = {};
  [...students].sort((a, b) => (a.branch + a.id).localeCompare(b.branch + b.id)).forEach((st) => {
    const b = st.branch.toUpperCase();
    if (!groups[b]) groups[b] = [];
    groups[b].push(st);
  });

  const allocations = [];
  let emptyByRule = 0;
  for (const hall of usable) {
    const grid = Array.from({ length: hall.rows }, () => Array(hall.columns).fill(null));
    for (let r = 0; r < hall.rows; r++) {
      for (let c = 0; c < hall.columns; c++) {
        const forbidden = new Set();
        if (antiCheating) {
          if (c > 0 && grid[r][c - 1]) forbidden.add(grid[r][c - 1]);
          if (r > 0 && grid[r - 1][c]) forbidden.add(grid[r - 1][c]);
          if (avoidDiagonal && r > 0) {
            if (c > 0 && grid[r - 1][c - 1]) forbidden.add(grid[r - 1][c - 1]);
            if (c + 1 < hall.columns && grid[r - 1][c + 1]) forbidden.add(grid[r - 1][c + 1]);
          }
        }
        const avail = Object.keys(groups).filter((b) => groups[b].length > 0);
        if (avail.length === 0) break;
        const valid = avail.filter((b) => !forbidden.has(b));
        if (valid.length === 0) {
          emptyByRule++;
          continue;
        }
        const chosen = valid.reduce((best, b) => (groups[b].length > groups[best].length ? b : best), valid[0]);
        const st = groups[chosen].shift();
        grid[r][c] = chosen;
        allocations.push({
          student_id: st.id,
          student_name: st.name,
          branch: st.branch,
          hall_id: hall.id,
          room_number: hall.room_number,
          rows: hall.rows,
          columns: hall.columns,
          row_num: r + 1,
          col_num: c + 1,
          seat_label: `R${r + 1}-C${c + 1}`,
        });
      }
    }
  }
  const rem = Object.values(groups).flat();
  const warnings = rem.length ? [`${rem.length} student(s) unseated (${emptyByRule} seat(s) left empty to preserve anti-cheating separation).`] : [];
  return {
    allocations,
    unassigned: rem.map((s) => ({ id: s.id, name: s.name, branch: s.branch, reason: "Left unseated to preserve anti-cheating separation or capacity." })),
    warnings,
    suggestion: rem.length ? { extra_seats_needed: rem.length, suggested_halls_needed: Math.ceil(rem.length / 20), assumed_hall_capacity: 20 } : null,
    stats: { total_students: students.length, total_capacity: totalCap, assigned: allocations.length, unassigned: rem.length, adjacency_conflicts: 0, halls_used: new Set(allocations.map((a) => a.hall_id)).size, empty_seats: totalCap - allocations.length },
  };
}

/* ---------- Auth & Role Shell ---------- */

function showAuthScreen() {
  document.getElementById("auth-screen").classList.remove("hidden");
  document.getElementById("app-shell").classList.add("hidden");
}

function applyRoleVisibility(role) {
  const hasFullAccess = role === "admin" || role === "staff";
  const isStudent = role === "student";

  document.querySelectorAll(".admin-only, .admin-only-panel").forEach((el) => el.classList.toggle("hidden", !hasFullAccess));
  document.querySelectorAll(".staff-admin-only").forEach((el) => el.classList.toggle("hidden", isStudent));
  document.getElementById("student-dashboard-card").classList.toggle("hidden", !isStudent);

  if (isStudent) {
    switchTab("dashboard");
  }
}

function showWorkspace(user) {
  state.user = user;
  document.getElementById("auth-screen").classList.add("hidden");
  document.getElementById("app-shell").classList.remove("hidden");
  const initials = (user.full_name || "EF").split(/\s+/).map((w) => w[0]).join("").slice(0, 2).toUpperCase();
  document.getElementById("user-avatar").textContent = initials || "EF";
  document.getElementById("user-name-label").textContent = user.full_name;
  document.getElementById("user-role-label").textContent = user.role.toUpperCase();
  applyRoleVisibility(user.role);
}

function handleSessionExpired() {
  state.token = null;
  state.user = null;
  safeStorageRemove(TOKEN_KEY);
  showAuthScreen();
  showAuthAlert("Your session has expired. Please sign in again.", "warning");
}

async function restoreSession() {
  state.token = safeStorageGet(TOKEN_KEY);
  if (!state.token) {
    showAuthScreen();
    return;
  }
  if (!state.online) {
    const offlineUser = safeStorageGet("examflow_offline_user");
    if (offlineUser) {
      try {
        showWorkspace(JSON.parse(offlineUser));
        await refreshData();
        return;
      } catch (_) {}
    }
    showAuthScreen();
    return;
  }
  try {
    const res = await apiRequest("/auth/me");
    showWorkspace(res.user);
    await refreshData();
  } catch (_) {
    state.token = null;
    safeStorageRemove(TOKEN_KEY);
    showAuthScreen();
  }
}

async function handleLogin(email, password, role) {
  clearAuthAlert();
  if (!email || !password) {
    showAuthAlert("Email and password are required.", "error");
    return;
  }
  if (state.online) {
    const res = await apiRequest("/auth/login", {
      method: "POST",
      body: JSON.stringify({ email, password, role }),
    });
    state.token = res.token;
    safeStorageSet(TOKEN_KEY, res.token);
    showWorkspace(res.user);
    await refreshData();
    showAlert(`Welcome back, ${res.user.full_name}.`, "success");
  } else {
    const demoUser = { id: 0, full_name: `Offline Demo (${role})`, email, role, student_id: role === "student" ? "2026CSE001" : "", student_id_approved: 1 };
    state.token = "offline-demo";
    safeStorageSet(TOKEN_KEY, state.token);
    safeStorageSet("examflow_offline_user", JSON.stringify(demoUser));
    showWorkspace(demoUser);
    await refreshData();
  }
}

async function handleRegister(fullName, email, studentId, password, confirm) {
  clearAuthAlert();
  if (!fullName || !email || !studentId) {
    showAuthAlert("Full name, email, and Student Roll/ID are required.", "error");
    return;
  }
  if (password.length < 6) {
    showAuthAlert("Password must be at least 6 characters.", "error");
    return;
  }
  if (password !== confirm) {
    showAuthAlert("Passwords do not match.", "error");
    return;
  }
  if (!state.online) {
    showAuthAlert("Account registration requires the live Python server.", "warning");
    return;
  }
  const res = await apiRequest("/auth/register", {
    method: "POST",
    body: JSON.stringify({ full_name: fullName, email, student_id: studentId, password }),
  });
  state.token = res.token;
  safeStorageSet(TOKEN_KEY, res.token);
  showWorkspace(res.user);
  await refreshData();
  showAlert("Account created! Your Roll/ID link is awaiting Admin approval.", "success");
}

async function handleLogout() {
  if (state.online && state.token) {
    try { await apiRequest("/auth/logout", { method: "POST", body: JSON.stringify({}) }); } catch (_) {}
  }
  state.token = null;
  state.user = null;
  safeStorageRemove(TOKEN_KEY);
  safeStorageRemove("examflow_offline_user");
  showAuthScreen();
}

/* ---------- Data Loading ---------- */

async function refreshData() {
  if (!state.user) return;
  if (!state.online) {
    const store = getOfflineStore();
    state.students = store.students;
    state.halls = store.halls;
    state.schedules = store.schedules;
    state.allocations = store.allocations;
    state.logs = store.logs;
    state.conflicts = [];
    state.users = [];
    if (!state.selectedScheduleId && state.schedules.length) state.selectedScheduleId = state.schedules[0].id;
    renderAll();
    return;
  }

  const role = state.user.role;
  const calls = [
    apiRequest("/students"),
    apiRequest("/halls"),
    apiRequest("/schedules"),
    apiRequest("/allocations"),
  ];
  if (role === "admin" || role === "staff") {
    calls.push(apiRequest("/conflicts"), apiRequest("/logs"), apiRequest("/users"));
  }

  const results = await Promise.all(calls);
  state.students = results[0].students || [];
  state.halls = results[1].halls || [];
  state.schedules = results[2].schedules || [];
  state.allocations = results[3].allocations || [];
  state.conflicts = (role === "admin" || role === "staff") ? (results[4].conflicts || []) : [];
  state.logs = (role === "admin" || role === "staff") ? (results[5].logs || []) : [];
  state.users = (role === "admin" || role === "staff") ? (results[6].users || []) : [];

  if (!state.selectedScheduleId || !state.schedules.some((s) => s.id === state.selectedScheduleId)) {
    state.selectedScheduleId = state.schedules[0]?.id ?? null;
  }
  renderAll();
}

/* ---------- Rendering ---------- */

function switchTab(tabName) {
  const titles = {
    dashboard: ["Dashboard", "Examination overview, remaining seats, and daily ledger"],
    students: ["Students", "Upload candidate spreadsheets, preview rows, and manage rolls"],
    halls: ["Exam Halls", "Configure room rows, columns (1–50), and maintenance status"],
    schedules: ["Exam Schedule", "Manage dates, start times, durations, and exam types"],
    allocate: ["Seat Allocation", "Strict anti-cheating seating engine with overlap protection"],
    seating: ["Seating Plan", "Door notices, R#-C# visual grids, Excel/CSV & PDF exports"],
    reports: ["Reports & Conflicts", "Conflict audits, activity logs, backup/restore & roles"],
  };
  document.querySelectorAll(".nav-item").forEach((n) => n.classList.toggle("active", n.dataset.tab === tabName));
  document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tabName}`));
  const [title, sub] = titles[tabName] || ["ExamFlow", ""];
  document.getElementById("page-title").textContent = title;
  document.getElementById("page-subtitle").textContent = sub;
  closeDrawer();
}

function closeDrawer() {
  document.getElementById("sidebar").classList.remove("open");
  document.getElementById("drawer-backdrop").classList.add("hidden");
}

function renderAll() {
  renderDashboard();
  renderStudents();
  renderHalls();
  renderSchedules();
  renderAllocationModule();
  renderSeatingPlan();
  renderReports();
}

function renderDashboard() {
  if (state.user?.role === "student") {
    const idLabel = document.getElementById("student-dash-identity");
    const box = document.getElementById("student-dash-seats");
    if (!state.user.student_id_approved) {
      idLabel.textContent = `Roll / ID: ${state.user.student_id || "Unassigned"} — Pending Admin Approval`;
      box.innerHTML = `<div class="alert alert-warning">Your Student Roll/ID link is awaiting Admin approval before your seat slip can be viewed.</div>`;
      return;
    }
    idLabel.textContent = `Approved Roll / ID: ${state.user.student_id}`;
    if (!state.allocations.length) {
      box.innerHTML = `<p class="muted">No exam seats have been allotted to your Roll/ID yet.</p>`;
      return;
    }
    box.innerHTML = state.allocations.map((a) => {
      const sc = state.schedules.find((s) => s.id === a.schedule_id) || {};
      return `
        <div class="venue-card">
          <div class="card-header" style="margin-bottom:6px;">
            <strong class="mono">${escapeHtml(a.room_number)} · ${escapeHtml(a.seat_label)}</strong>
            <span class="status-pill status-green">ALLOTTED</span>
          </div>
          <div><strong>${escapeHtml(sc.subject || "Examination")}</strong></div>
          <div class="muted">${escapeHtml(sc.exam_date || "")} · ${escapeHtml(sc.exam_time || "")} (${sc.duration_minutes || 180} min)</div>
          <div style="margin-top:6px;">Candidate: <strong>${escapeHtml(a.student_name)}</strong> (<span class="mono">${escapeHtml(a.student_id)}</span>)</div>
        </div>
      `;
    }).join("");
    return;
  }

  const availHalls = state.halls.filter((h) => h.status !== "maintenance");
  const maintHalls = state.halls.length - availHalls.length;
  const totalCap = availHalls.reduce((s, h) => s + Number(h.total_capacity), 0);
  const branches = [...new Set(state.students.map((s) => s.branch.toUpperCase()))];
  const countsByType = { Theory: 0, Lab: 0, Viva: 0, Competitive: 0 };
  state.schedules.forEach((sc) => { countsByType[sc.exam_type] = (countsByType[sc.exam_type] || 0) + 1; });

  const dashSelect = document.getElementById("dashboard-schedule-select");
  dashSelect.innerHTML = state.schedules.length
    ? state.schedules.map((sc) => `<option value="${sc.id}">[${escapeHtml(sc.exam_type)}] ${escapeHtml(sc.subject)} (${escapeHtml(sc.exam_date)})</option>`).join("")
    : `<option value="">No schedules</option>`;
  if (state.selectedScheduleId) dashSelect.value = String(state.selectedScheduleId);
  const activeId = Number(dashSelect.value || state.selectedScheduleId || 0);
  const schedAllocs = state.allocations.filter((a) => a.schedule_id === activeId);
  const hallsUsedCount = new Set(schedAllocs.map((a) => a.hall_id)).size;
  const freeSeats = Math.max(0, totalCap - schedAllocs.length);

  document.getElementById("stat-students").textContent = state.students.length;
  document.getElementById("stat-branches-meta").textContent = `${branches.length} branch(es)`;
  document.getElementById("stat-halls").textContent = hallsUsedCount;
  document.getElementById("stat-halls-meta").textContent = `${availHalls.length} available · ${maintHalls} maintenance`;
  document.getElementById("stat-capacity").textContent = totalCap;
  document.getElementById("stat-capacity-meta").textContent = state.students.length > totalCap ? `Deficit of ${state.students.length - totalCap} seats` : "Ready for seating";
  document.getElementById("stat-remaining").textContent = `${schedAllocs.length}/${totalCap}`;
  document.getElementById("stat-remaining-meta").textContent = `${schedAllocs.length} allocated · ${freeSeats} free`;

  const sumBar = document.getElementById("dashboard-remaining-summary");
  const pct = totalCap ? Math.min(100, Math.round((schedAllocs.length / totalCap) * 100)) : 0;
  sumBar.innerHTML = `
    <div class="bar-row-top">
      <span>Overall Occupancy</span>
      <span>${schedAllocs.length} / ${totalCap} seats occupied (${freeSeats} free · ${pct}%)</span>
    </div>
    <div class="progress-track"><div class="progress-fill ${pct >= 100 ? "full" : pct >= 80 ? "warn" : ""}" style="width:${pct}%"></div></div>
  `;

  const venueGrid = document.getElementById("dashboard-venue-remaining");
  if (!state.halls.length) {
    venueGrid.innerHTML = `<p class="muted">Add exam halls to track room capacities.</p>`;
  } else {
    venueGrid.innerHTML = state.halls.map((h) => {
      const occ = schedAllocs.filter((a) => a.hall_id === h.id).length;
      const cap = Number(h.total_capacity);
      const free = h.status === "maintenance" ? 0 : Math.max(0, cap - occ);
      const rPct = cap ? Math.min(100, Math.round((occ / cap) * 100)) : 0;
      return `
        <div class="venue-card">
          <div class="card-header" style="margin-bottom:6px;">
            <strong>${escapeHtml(h.room_number)}</strong>
            <span class="status-pill ${h.status === "maintenance" ? "status-red" : free === 0 ? "status-amber" : "status-green"}">
              ${h.status === "maintenance" ? "MAINT" : `${free} FREE`}
            </span>
          </div>
          <div class="muted">${escapeHtml(h.room_type)} · ${h.rows}×${h.columns} (${cap} seats)</div>
          <div class="progress-track"><div class="progress-fill ${rPct >= 100 ? "full" : rPct >= 80 ? "warn" : ""}" style="width:${rPct}%"></div></div>
        </div>
      `;
    }).join("");
  }

  // 4-Step Tracker
  const stepsDone = [
    state.students.length > 0,
    availHalls.length > 0,
    state.schedules.length > 0,
    state.allocations.length > 0,
  ];
  const stepTexts = [
    state.students.length ? `${state.students.length} student(s)` : "Pending",
    availHalls.length ? `${availHalls.length} hall(s) (${totalCap} seats)` : "Pending",
    state.schedules.length ? `${state.schedules.length} schedule(s)` : "Pending",
    state.allocations.length ? "Plan allotted" : "Pending",
  ];
  stepsDone.forEach((done, idx) => {
    const el = document.getElementById(`wf-status-${idx + 1}`);
    el.textContent = stepTexts[idx];
    el.classList.toggle("done", done);
  });

  // Branch Distribution
  const branchBox = document.getElementById("dashboard-branch-bars");
  if (!state.students.length) {
    branchBox.innerHTML = `<p class="muted">No student records yet. Upload candidates or click Load 100-Student Demo.</p>`;
  } else {
    const counts = {};
    state.students.forEach((s) => { counts[s.branch] = (counts[s.branch] || 0) + 1; });
    branchBox.innerHTML = Object.entries(counts)
      .sort((a, b) => b[1] - a[1])
      .map(([br, cnt]) => {
        const bPct = Math.round((cnt / state.students.length) * 100);
        return `
          <div>
            <div class="bar-row-top"><span>${escapeHtml(br)}</span><span>${cnt} (${bPct}%)</span></div>
            <div class="progress-track"><div class="progress-fill" style="width:${bPct}%"></div></div>
          </div>
        `;
      }).join("");
  }

  const notifBox = document.getElementById("dashboard-notifications");
  notifBox.innerHTML = state.logs.length
    ? state.logs.slice(0, 5).map((l) => `
      <div class="notif-item ${escapeHtml(l.type)}">
        <div><strong>${escapeHtml(l.title)}</strong></div>
        <div class="muted">${escapeHtml(l.message)}</div>
      </div>
    `).join("")
    : `<p class="muted">No activity logs yet.</p>`;
}

function renderPagination(container, totalItems, currentPage, pageSize, onPage) {
  const totalPages = Math.max(1, Math.ceil(totalItems / pageSize));
  if (totalItems <= pageSize) {
    container.innerHTML = totalItems ? `<span class="muted">Showing all ${totalItems} item(s)</span>` : "";
    return;
  }
  container.innerHTML = `
    <span class="muted">Page ${currentPage} of ${totalPages} (${totalItems} total)</span>
    <div class="inline-actions">
      <button type="button" class="btn btn-secondary btn-sm" ${currentPage <= 1 ? "disabled" : ""} data-pg="${currentPage - 1}">Previous</button>
      <button type="button" class="btn btn-secondary btn-sm" ${currentPage >= totalPages ? "disabled" : ""} data-pg="${currentPage + 1}">Next</button>
    </div>
  `;
  container.querySelectorAll("[data-pg]").forEach((btn) => {
    btn.addEventListener("click", () => onPage(Number(btn.dataset.pg)));
  });
}

function renderStudents() {
  const branches = [...new Set(state.students.map((s) => s.branch))].sort();
  const filterSel = document.getElementById("student-branch-filter");
  const curFilter = filterSel.value;
  filterSel.innerHTML = `<option value="">All Branches</option>` + branches.map((b) => `<option value="${escapeHtml(b)}">${escapeHtml(b)}</option>`).join("");
  filterSel.value = branches.includes(curFilter) ? curFilter : "";

  const q = document.getElementById("student-search").value.trim().toLowerCase();
  const brFilter = filterSel.value;
  const filtered = state.students.filter((s) => {
    if (brFilter && s.branch !== brFilter) return false;
    if (!q) return true;
    return s.id.toLowerCase().includes(q) || s.name.toLowerCase().includes(q) || s.branch.toLowerCase().includes(q);
  });

  document.getElementById("student-count-label").textContent = state.students.length;
  const tbody = document.getElementById("students-tbody");
  const pagEl = document.getElementById("students-pagination");

  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="4" class="muted">No students found. Upload a candidate file or add a student manually.</td></tr>`;
    pagEl.innerHTML = "";
    return;
  }

  const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  if (state.studentsPage > totalPages) state.studentsPage = totalPages;
  const slice = filtered.slice((state.studentsPage - 1) * PAGE_SIZE, state.studentsPage * PAGE_SIZE);
  const isAdmin = state.user?.role === "admin" || state.user?.role === "staff";

  tbody.innerHTML = slice.map((s) => `
    <tr>
      <td class="mono"><strong>${escapeHtml(s.id)}</strong></td>
      <td>${escapeHtml(s.name)}</td>
      <td><span class="branch-pill ${getBranchClass(s.branch)}">${escapeHtml(s.branch)}</span></td>
      <td class="admin-only ${isAdmin ? "" : "hidden"}">
        <div class="inline-actions">
          <button type="button" class="btn btn-secondary btn-sm" data-edit-stu="${escapeHtml(s.id)}">Edit</button>
          <button type="button" class="btn btn-danger-outline btn-sm" data-del-stu="${escapeHtml(s.id)}">Delete</button>
        </div>
      </td>
    </tr>
  `).join("");

  tbody.querySelectorAll("[data-edit-stu]").forEach((b) => b.addEventListener("click", () => startEditStudent(b.dataset.editStu)));
  tbody.querySelectorAll("[data-del-stu]").forEach((b) => b.addEventListener("click", () => deleteStudent(b.dataset.delStu)));

  renderPagination(pagEl, filtered.length, state.studentsPage, PAGE_SIZE, (p) => {
    state.studentsPage = p;
    renderStudents();
  });
}

function renderHallMiniPreview() {
  const rows = Math.min(10, Math.max(1, Number(document.getElementById("hall-rows").value) || 4));
  const cols = Math.min(12, Math.max(1, Number(document.getElementById("hall-cols").value) || 5));
  const rawR = Math.max(1, Number(document.getElementById("hall-rows").value) || 1);
  const rawC = Math.max(1, Number(document.getElementById("hall-cols").value) || 1);
  document.getElementById("hall-capacity-preview").textContent = `${rawR * rawC} Seats (${rawR} × ${rawC})`;

  const preview = document.getElementById("hall-mini-preview");
  preview.style.gridTemplateColumns = `repeat(${cols}, 1fr)`;
  preview.innerHTML = Array.from({ length: rows * cols }, () => `<span class="mini-cell"></span>`).join("");
}

function renderHalls() {
  const availCap = state.halls.filter((h) => h.status !== "maintenance").reduce((s, h) => s + Number(h.total_capacity), 0);
  document.getElementById("halls-total-badge").textContent = `${availCap} Available Seats`;
  const grid = document.getElementById("halls-grid");
  if (!state.halls.length) {
    grid.innerHTML = `<p class="muted">No halls configured yet. Add your first exam hall on the left.</p>`;
    return;
  }
  const isAdmin = state.user?.role === "admin" || state.user?.role === "staff";
  grid.innerHTML = state.halls.map((h) => `
    <div class="hall-card ${h.status === "maintenance" ? "maintenance" : ""}">
      <div class="card-header" style="margin-bottom:6px;">
        <strong>${escapeHtml(h.room_number)}</strong>
        <span class="status-pill ${h.status === "maintenance" ? "status-red" : "status-green"}">${h.status === "maintenance" ? "MAINT" : "READY"}</span>
      </div>
      <div class="muted">${escapeHtml(h.room_type)} · ${h.rows} Rows × ${h.columns} Cols</div>
      <div style="margin:6px 0 10px;"><strong>${h.total_capacity} Seats</strong></div>
      ${isAdmin ? `
        <div class="inline-actions">
          <button type="button" class="btn btn-secondary btn-sm" data-edit-hall="${h.id}">Edit</button>
          <button type="button" class="btn btn-danger-outline btn-sm" data-del-hall="${h.id}">Delete</button>
        </div>
      ` : ""}
    </div>
  `).join("");

  grid.querySelectorAll("[data-edit-hall]").forEach((b) => b.addEventListener("click", () => startEditHall(Number(b.dataset.editHall))));
  grid.querySelectorAll("[data-del-hall]").forEach((b) => b.addEventListener("click", () => deleteHall(Number(b.dataset.delHall))));
}

function renderSchedules() {
  const filterType = document.getElementById("schedule-type-filter").value;
  const filtered = state.schedules.filter((s) => !filterType || s.exam_type === filterType);
  const tbody = document.getElementById("schedules-tbody");
  const isAdmin = state.user?.role === "admin" || state.user?.role === "staff";

  if (!filtered.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="muted">No schedules created yet. Create an exam schedule to continue.</td></tr>`;
  } else {
    tbody.innerHTML = filtered.map((sc) => {
      const statusBadge = sc.plan_outdated
        ? `<span class="status-pill status-amber">OUTDATED</span>`
        : sc.seated_count > 0
          ? `<span class="status-pill status-green">ALLOTTED</span>`
          : `<span class="status-pill status-red">PENDING</span>`;
      return `
        <tr>
          <td class="mono">${escapeHtml(sc.exam_date)}</td>
          <td>${escapeHtml(sc.exam_time)}<div class="muted">${sc.duration_minutes || 180} min</div></td>
          <td><strong>${escapeHtml(sc.subject)}</strong></td>
          <td>${escapeHtml(sc.exam_type)}</td>
          <td>${escapeHtml(sc.branch)}</td>
          <td class="mono">${sc.eligible_count ?? 0} / ${sc.seated_count ?? 0}</td>
          <td>${statusBadge}</td>
          <td class="admin-only ${isAdmin ? "" : "hidden"}">
            <div class="inline-actions">
              <button type="button" class="btn btn-secondary btn-sm" data-edit-sched="${sc.id}">Edit</button>
              <button type="button" class="btn btn-danger-outline btn-sm" data-del-sched="${sc.id}">Delete</button>
            </div>
          </td>
        </tr>
      `;
    }).join("");

    tbody.querySelectorAll("[data-edit-sched]").forEach((b) => b.addEventListener("click", () => startEditSchedule(Number(b.dataset.editSched))));
    tbody.querySelectorAll("[data-del-sched]").forEach((b) => b.addEventListener("click", () => deleteSchedule(Number(b.dataset.delSched))));
  }

  ["allocate-schedule-select", "seating-schedule-select", "quick-allot-schedule-select"].forEach((id) => {
    const sel = document.getElementById(id);
    if (!sel) return;
    sel.innerHTML = state.schedules.length
      ? state.schedules.map((sc) => `<option value="${sc.id}">[${escapeHtml(sc.exam_type)}] ${escapeHtml(sc.exam_date)} · ${escapeHtml(sc.exam_time)} — ${escapeHtml(sc.subject)}</option>`).join("")
      : `<option value="">Auto-create today's schedule on click</option>`;
    if (state.selectedScheduleId) sel.value = String(state.selectedScheduleId);
  });
}

function renderAllocationModule() {
  const scId = Number(document.getElementById("allocate-schedule-select").value || state.selectedScheduleId || 0);
  const sc = state.schedules.find((s) => s.id === scId);
  const metaEl = document.getElementById("allocate-exam-meta");
  const checklistEl = document.getElementById("allocate-halls-checklist");
  const bookedIds = new Set((sc?.overlapping_booked_hall_ids) || []);

  if (!sc) {
    metaEl.textContent = "Create or select an exam schedule first.";
    checklistEl.innerHTML = "";
    updateSelectedCapacity();
    return;
  }

  metaEl.innerHTML = `
    <strong>${escapeHtml(sc.subject)}</strong> (${escapeHtml(sc.exam_type)})<br/>
    Date: ${escapeHtml(sc.exam_date)} · ${escapeHtml(sc.exam_time)} (${sc.duration_minutes || 180} min)<br/>
    Eligible candidates: <strong>${sc.eligible_count ?? 0}</strong> · Current seated: <strong>${sc.seated_count ?? 0}</strong>
    ${sc.plan_outdated ? ` · <span class="status-pill status-amber">Plan Outdated</span>` : ""}
  `;

  if (!state.halls.length) {
    checklistEl.innerHTML = `<p class="muted">No exam halls available.</p>`;
  } else {
    checklistEl.innerHTML = state.halls.map((h) => {
      const isMaint = h.status === "maintenance";
      const isBooked = bookedIds.has(h.id);
      const disabled = isMaint || isBooked;
      const reason = isMaint ? "Maintenance" : isBooked ? "Booked (overlapping exam)" : "Available";
      return `
        <label class="hall-check-item ${disabled ? "disabled" : ""}">
          <input type="checkbox" class="alloc-hall-cb" value="${h.id}" data-cap="${h.total_capacity}" data-type="${escapeHtml(h.room_type)}" ${disabled ? "disabled" : "checked"} />
          <div>
            <strong>${escapeHtml(h.room_number)}</strong> (${h.total_capacity} seats)<br/>
            <span class="muted">${escapeHtml(h.room_type)} · ${reason}</span>
          </div>
        </label>
      `;
    }).join("");
    checklistEl.querySelectorAll(".alloc-hall-cb").forEach((cb) => cb.addEventListener("change", updateSelectedCapacity));
  }
  updateSelectedCapacity();
}

function updateSelectedCapacity() {
  const scId = Number(document.getElementById("allocate-schedule-select").value || state.selectedScheduleId || 0);
  const sc = state.schedules.find((s) => s.id === scId);
  const eligible = sc ? Number(sc.eligible_count || 0) : 0;
  let selectedCap = 0;
  document.querySelectorAll(".alloc-hall-cb:checked").forEach((cb) => { selectedCap += Number(cb.dataset.cap || 0); });
  document.getElementById("selected-capacity-pill").textContent = `${selectedCap} Seats Selected`;

  const preEl = document.getElementById("pre-allocation-check");
  if (!sc) {
    preEl.classList.add("hidden");
    return;
  }
  preEl.classList.remove("hidden");
  if (selectedCap < eligible) {
    preEl.className = "alert alert-warning";
    preEl.textContent = `Capacity deficit: ${eligible} eligible students vs ${selectedCap} selected seats (${eligible - selectedCap} short).`;
  } else {
    preEl.className = "alert alert-success";
    preEl.textContent = `Capacity check ready: ${selectedCap} selected seats for ${eligible} eligible students.`;
  }
}

function renderSeatingPlan() {
  const scId = Number(document.getElementById("seating-schedule-select").value || state.selectedScheduleId || 0);
  const sc = state.schedules.find((s) => s.id === scId);
  const rows = state.allocations.filter((a) => !scId || a.schedule_id === scId);

  const exportXlsxBtn = document.getElementById("btn-export-xlsx");
  const exportCsvBtn = document.getElementById("btn-export-csv");
  const printBtn = document.getElementById("btn-print-pdf");
  const emptyState = document.getElementById("seating-empty-state");
  const printHeader = document.getElementById("seating-print-header");
  const doorCard = document.getElementById("door-notice-card");
  const gridsBox = document.getElementById("seating-grids-container");
  const roomsPagEl = document.getElementById("seating-rooms-pagination");
  const masterCard = document.getElementById("master-table-card");
  const studentBanner = document.getElementById("student-own-seat-banner");

  if (state.user?.role === "student") {
    studentBanner.classList.remove("hidden");
    if (!state.user.student_id_approved) {
      studentBanner.className = "alert alert-warning";
      studentBanner.textContent = "Your Student Roll/ID link is awaiting Admin approval.";
    } else if (rows.length) {
      studentBanner.className = "alert alert-success";
      studentBanner.textContent = `Your assigned seat is ${rows[0].room_number} · ${rows[0].seat_label}.`;
    } else {
      studentBanner.className = "alert alert-warning";
      studentBanner.textContent = "No seat assigned to your Roll/ID for this schedule yet.";
    }
  } else {
    studentBanner.classList.add("hidden");
  }

  const hasRows = rows.length > 0;
  exportXlsxBtn.disabled = !hasRows;
  exportCsvBtn.disabled = !hasRows;
  printBtn.disabled = !hasRows;
  emptyState.classList.toggle("hidden", hasRows);
  printHeader.classList.toggle("hidden", !hasRows);
  doorCard.classList.toggle("hidden", !hasRows || state.user?.role === "student");
  masterCard.classList.toggle("hidden", !hasRows);

  if (!hasRows) {
    gridsBox.innerHTML = "";
    roomsPagEl.classList.add("hidden");
    return;
  }

  if (sc) {
    document.getElementById("print-exam-subject").textContent = `${sc.subject} (${sc.exam_type})`;
    document.getElementById("print-exam-details").textContent = `${sc.exam_date} · ${sc.exam_time} (${sc.duration_minutes || 180} min) · ${sc.branch}`;
  }

  const q = (document.getElementById("allocation-search")?.value || "").trim().toLowerCase();
  const byRoom = {};
  rows.forEach((a) => {
    if (!byRoom[a.room_number]) {
      const hMeta = state.halls.find((h) => h.room_number === a.room_number) || { rows: a.rows || 4, columns: a.columns || 5, total_capacity: (a.rows || 4) * (a.columns || 5) };
      byRoom[a.room_number] = { rows: Number(hMeta.rows), columns: Number(hMeta.columns), capacity: Number(hMeta.total_capacity), seats: {}, list: [] };
    }
    byRoom[a.room_number].seats[`${a.row_num}-${a.col_num}`] = a;
    byRoom[a.room_number].list.push(a);
  });

  const roomEntries = Object.entries(byRoom).sort((a, b) => a[0].localeCompare(b[0]));
  document.getElementById("print-exam-stats").innerHTML = `
    <span class="status-pill status-green">${rows.length} Seated</span>
    <span class="badge badge-neutral">${roomEntries.length} Hall(s)</span>
  `;

  document.getElementById("door-notice-grid").innerHTML = roomEntries.map(([room, info]) => {
    const branches = [...new Set(info.list.map((s) => s.branch))].sort();
    const ids = info.list.map((s) => s.student_id).sort();
    const free = Math.max(0, info.capacity - info.list.length);
    return `
      <div class="door-notice-item">
        <div><strong>${escapeHtml(room)}</strong> · ${info.list.length} / ${info.capacity} occupied (${free} free)</div>
        <div class="muted">Branches: ${escapeHtml(branches.join(", "))}</div>
        <div class="muted mono">Rolls: ${escapeHtml(ids[0])} -> ${escapeHtml(ids[ids.length - 1])}</div>
      </div>
    `;
  }).join("");

  // Visual Grids (paginated on screen so 5,000-seat runs remain instant)
  const totalRoomPages = Math.max(1, Math.ceil(roomEntries.length / ROOMS_PER_PAGE));
  if (state.roomsPage > totalRoomPages) state.roomsPage = totalRoomPages;
  const visibleRooms = roomEntries.slice((state.roomsPage - 1) * ROOMS_PER_PAGE, state.roomsPage * ROOMS_PER_PAGE);

  if (roomEntries.length > ROOMS_PER_PAGE) {
    roomsPagEl.classList.remove("hidden");
    renderPagination(roomsPagEl, roomEntries.length, state.roomsPage, ROOMS_PER_PAGE, (p) => {
      state.roomsPage = p;
      renderSeatingPlan();
    });
  } else {
    roomsPagEl.classList.add("hidden");
  }

  gridsBox.innerHTML = visibleRooms.map(([room, info]) => {
    const cells = [];
    for (let r = 1; r <= info.rows; r++) {
      for (let c = 1; c <= info.columns; c++) {
        const s = info.seats[`${r}-${c}`];
        if (s) {
          const hit = q && (
            s.student_id.toLowerCase().includes(q) ||
            s.student_name.toLowerCase().includes(q) ||
            s.branch.toLowerCase().includes(q) ||
            room.toLowerCase().includes(q)
          );
          cells.push(`
            <div class="seat-box ${hit ? "highlight" : ""}">
              <div class="seat-top">
                <span class="seat-label">${escapeHtml(s.seat_label)}</span>
                <span class="branch-pill ${getBranchClass(s.branch)}">${escapeHtml(s.branch)}</span>
              </div>
              <div class="seat-id">${escapeHtml(s.student_id)}</div>
              <div class="seat-name" title="${escapeHtml(s.student_name)}">${escapeHtml(s.student_name)}</div>
            </div>
          `);
        } else {
          cells.push(`<div class="seat-box empty"><span class="seat-label">R${r}-C${c}</span><span>Empty</span></div>`);
        }
      }
    }
    return `
      <div class="room-grid-card">
        <div class="room-grid-header">
          <h3>${escapeHtml(room)}</h3>
          <span class="muted">${info.list.length} / ${info.capacity} seats occupied</span>
        </div>
        <div class="invigilator-desk">FRONT / INVIGILATOR DESK</div>
        <div class="seat-grid-scroll">
          <div class="seat-grid" style="grid-template-columns: repeat(${info.columns}, minmax(112px, 1fr));">
            ${cells.join("")}
          </div>
        </div>
      </div>
    `;
  }).join("");

  // Master Table grouped by Room
  const filteredRows = rows.filter((a) => !q || (
    a.room_number.toLowerCase().includes(q) ||
    a.student_id.toLowerCase().includes(q) ||
    a.student_name.toLowerCase().includes(q) ||
    a.branch.toLowerCase().includes(q)
  ));
  document.getElementById("master-table-count").textContent = `${filteredRows.length} seat(s)`;
  const totalAllocPages = Math.max(1, Math.ceil(filteredRows.length / PAGE_SIZE));
  if (state.allocationsPage > totalAllocPages) state.allocationsPage = totalAllocPages;
  const tableSlice = filteredRows.slice((state.allocationsPage - 1) * PAGE_SIZE, state.allocationsPage * PAGE_SIZE);

  let lastRoom = "";
  const tbodyHtml = [];
  tableSlice.forEach((a) => {
    if (a.room_number !== lastRoom) {
      lastRoom = a.room_number;
      tbodyHtml.push(`<tr class="room-group-row"><td colspan="7">${escapeHtml(a.room_number)}</td></tr>`);
    }
    tbodyHtml.push(`
      <tr>
        <td class="mono">${escapeHtml(a.room_number)}</td>
        <td class="mono">${escapeHtml(a.seat_label)}</td>
        <td>${a.row_num}</td>
        <td>${a.col_num}</td>
        <td class="mono"><strong>${escapeHtml(a.student_id)}</strong></td>
        <td>${escapeHtml(a.student_name)}</td>
        <td><span class="branch-pill ${getBranchClass(a.branch)}">${escapeHtml(a.branch)}</span></td>
      </tr>
    `);
  });
  document.getElementById("allocations-tbody").innerHTML = tbodyHtml.join("");
  renderPagination(document.getElementById("allocations-pagination"), filteredRows.length, state.allocationsPage, PAGE_SIZE, (p) => {
    state.allocationsPage = p;
    renderSeatingPlan();
  });
}

function renderReports() {
  const pill = document.getElementById("btn-conflicts-pill");
  const navBadge = document.getElementById("nav-conflict-count");
  const count = state.conflicts.length;
  pill.textContent = `Conflicts: ${count}`;
  pill.className = `badge clickable-badge staff-admin-only ${count > 0 ? "badge-danger" : "badge-online"}`;
  navBadge.textContent = String(count);
  navBadge.classList.toggle("hidden", count === 0);

  const confBox = document.getElementById("conflicts-list");
  confBox.innerHTML = count
    ? state.conflicts.map((c) => `
      <div class="conflict-item ${escapeHtml(c.severity)}">
        <div><strong>${escapeHtml(c.category)}</strong></div>
        <div>${escapeHtml(c.message)}</div>
      </div>
    `).join("")
    : `<div class="alert alert-success" style="margin:0;">Zero conflicts or capacity deficits found.</div>`;

  const logsBox = document.getElementById("reports-notifications-list");
  logsBox.innerHTML = state.logs.length
    ? state.logs.map((l) => `
      <div class="notif-item ${escapeHtml(l.type)}">
        <div class="card-header" style="margin-bottom:2px;">
          <strong>${escapeHtml(l.title)}</strong>
          <span class="muted">${escapeHtml(l.actor)}</span>
        </div>
        <div class="muted">${escapeHtml(l.message)}</div>
      </div>
    `).join("")
    : `<p class="muted">No activity logs recorded yet.</p>`;

  const usersTbody = document.getElementById("users-tbody");
  if (!state.users.length) {
    usersTbody.innerHTML = `<tr><td colspan="5" class="muted">No user accounts loaded.</td></tr>`;
    return;
  }
  usersTbody.innerHTML = state.users.map((u) => `
    <tr data-user-row="${u.id}">
      <td><strong>${escapeHtml(u.full_name)}</strong><div class="muted">${escapeHtml(u.email)}</div></td>
      <td>
        <select class="user-role-sel" aria-label="Role for ${escapeHtml(u.email)}">
          <option value="admin" ${u.role === "admin" ? "selected" : ""}>Admin</option>
          <option value="staff" ${u.role === "staff" ? "selected" : ""}>Staff</option>
          <option value="student" ${u.role === "student" ? "selected" : ""}>Student</option>
        </select>
      </td>
      <td><input type="text" class="user-sid-inp mono" value="${escapeHtml(u.student_id || "")}" placeholder="Roll/ID" /></td>
      <td>
        <label class="checkbox-label">
          <input type="checkbox" class="user-approved-cb" ${u.student_id_approved ? "checked" : ""} />
          Approved
        </label>
      </td>
      <td>
        <div class="inline-actions">
          <button type="button" class="btn btn-secondary btn-sm btn-save-user" data-uid="${u.id}">Save</button>
          <button type="button" class="btn btn-danger-outline btn-sm btn-del-user" data-uid="${u.id}">Remove</button>
        </div>
      </td>
    </tr>
  `).join("");

  usersTbody.querySelectorAll(".btn-save-user").forEach((btn) => btn.addEventListener("click", () => updateUserAccount(Number(btn.dataset.uid))));
  usersTbody.querySelectorAll(".btn-del-user").forEach((btn) => btn.addEventListener("click", () => deleteUserAccount(Number(btn.dataset.uid))));
}

/* ---------- Student File Upload, Preview & Mapping ---------- */

async function readSelectedFilePayload(file) {
  if (!file) throw new Error("Choose a spreadsheet file first.");
  if (file.size === 0) throw new Error("Selected file is empty.");
  if (file.size > MAX_UPLOAD_BYTES) throw new Error("File size exceeds the 10 MB limit.");
  const lower = file.name.toLowerCase();
  const ext = lower.includes(".") ? "." + lower.split(".").pop() : "";
  if (!ALLOWED_EXTS.includes(ext)) {
    throw new Error(`Unsupported file type '${ext || "unknown"}'. Allowed: .xlsx, .xls, .csv, .tsv, .txt, .json.`);
  }

  // Use SheetJS for binary .xls (BIFF) or .xlsx so leading zeros & formats survive cleanly; send base64 for text/json/xlsx
  if (ext === ".xls" && typeof XLSX !== "undefined") {
    const buf = await file.arrayBuffer();
    const head = new Uint8Array(buf.slice(0, 8));
    const isBinaryBiff = head[0] === 0xD0 && head[1] === 0xCF;
    if (isBinaryBiff) {
      const wb = XLSX.read(buf, { type: "array", raw: false });
      const firstSheet = wb.Sheets[wb.SheetNames[0]];
      const rows = XLSX.utils.sheet_to_json(firstSheet, { header: 1, raw: false, defval: "" });
      return { filename: file.name, rows };
    }
  }

  const bytes = new Uint8Array(await file.arrayBuffer());
  let binary = "";
  const chunk = 0x8000;
  for (let i = 0; i < bytes.length; i += chunk) {
    binary += String.fromCharCode(...bytes.subarray(i, i + chunk));
  }
  return { filename: file.name, content_base64: btoa(binary) };
}

async function previewStudentImport(columnMap = null) {
  const file = document.getElementById("csv-file-input").files[0];
  if (!file && !state.pendingUploadPayload) {
    showAlert("Choose a file (.xlsx, .xls, .csv, .tsv, .txt, .json) first.", "error");
    return;
  }
  if (file) {
    state.pendingUploadPayload = await readSelectedFilePayload(file);
  }
  state.pendingColumnMap = columnMap;
  const strict = document.getElementById("opt-strict-columns").checked;

  if (!state.online) {
    showAlert("File preview & validation require the Python server; offline mode supports manual adds.", "warning");
    return;
  }

  const res = await apiRequest(
    "/students/import/preview",
    {
      method: "POST",
      body: JSON.stringify({
        ...state.pendingUploadPayload,
        strict_columns: strict,
        column_map: columnMap,
      }),
    },
    30000
  );
  renderImportPreview(res);
}

function renderImportPreview(res) {
  const panel = document.getElementById("import-preview-panel");
  const mapBox = document.getElementById("column-mapping-box");
  const sumBar = document.getElementById("preview-summary-bar");
  const detailBox = document.getElementById("preview-rows-detail");
  const commitBtn = document.getElementById("btn-commit-import");

  panel.classList.remove("hidden");

  if (res.needs_mapping) {
    mapBox.classList.remove("hidden");
    const opts = `<option value="">-- Select column --</option>` + res.detected_headers.map((h, i) => `<option value="${i}">${escapeHtml(h || `Column ${i + 1}`)}</option>`).join("");
    ["map-col-id", "map-col-name", "map-col-branch"].forEach((id) => {
      document.getElementById(id).innerHTML = opts;
    });
    if (res.suggested_mapping.id !== undefined) document.getElementById("map-col-id").value = String(res.suggested_mapping.id);
    if (res.suggested_mapping.name !== undefined) document.getElementById("map-col-name").value = String(res.suggested_mapping.name);
    if (res.suggested_mapping.branch !== undefined) document.getElementById("map-col-branch").value = String(res.suggested_mapping.branch);
    sumBar.innerHTML = `<span class="status-pill status-amber">Map columns to continue</span>`;
    detailBox.innerHTML = "";
    commitBtn.disabled = true;
    return;
  }

  mapBox.classList.add("hidden");
  commitBtn.disabled = false;
  const s = res.summary;
  sumBar.innerHTML = `
    <span class="badge badge-neutral">Total: ${s.total_rows}</span>
    <span class="status-pill status-green">New: ${s.new_count}</span>
    <span class="status-pill status-amber">Duplicates: ${s.duplicate_count}</span>
    <span class="status-pill status-red">Invalid: ${s.invalid_count}</span>
  `;

  const previewItems = [
    ...res.invalid_rows.slice(0, 50).map((r) => `<tr><td class="mono">${r.row_number}</td><td><span class="status-pill status-red">INVALID</span></td><td colspan="2">${escapeHtml(r.reason)}</td></tr>`),
    ...res.duplicate_rows.slice(0, 50).map((r) => `<tr><td class="mono">${r.row_number}</td><td><span class="status-pill status-amber">DUP (${escapeHtml(r.source)})</span></td><td class="mono">${escapeHtml(r.id)}</td><td>${escapeHtml(r.name)} (${escapeHtml(r.branch)})</td></tr>`),
    ...res.new_rows.slice(0, 50).map((r) => `<tr><td class="mono">${r.row_number}</td><td><span class="status-pill status-green">NEW</span></td><td class="mono">${escapeHtml(r.id)}</td><td>${escapeHtml(r.name)} (${escapeHtml(r.branch)})</td></tr>`),
  ];
  detailBox.innerHTML = previewItems.length
    ? `<table><thead><tr><th>Row #</th><th>Status</th><th>ID / Info</th><th>Details</th></tr></thead><tbody>${previewItems.join("")}</tbody></table>`
    : `<p class="muted" style="padding:10px;">No data rows found.</p>`;
}

async function commitStudentImport() {
  if (!state.pendingUploadPayload) return;
  const duplicateMode = document.getElementById("opt-update-duplicates").checked ? "update" : "skip";
  const strict = document.getElementById("opt-strict-columns").checked;
  const res = await apiRequest(
    "/students/import/commit",
    {
      method: "POST",
      body: JSON.stringify({
        ...state.pendingUploadPayload,
        duplicate_mode: duplicateMode,
        strict_columns: strict,
        column_map: state.pendingColumnMap,
      }),
    },
    60000
  );
  document.getElementById("import-preview-panel").classList.add("hidden");
  document.getElementById("csv-file-input").value = "";
  document.getElementById("selected-file-label").textContent = "No file selected yet";
  state.pendingUploadPayload = null;
  state.pendingColumnMap = null;
  await refreshData();
  showAlert(`Imported ${res.inserted} new, updated ${res.updated}, skipped ${res.skipped} duplicate(s).`, "success");
}

async function directImportStudents() {
  const file = document.getElementById("csv-file-input").files[0];
  if (!file) {
    showAlert("Choose an Excel or CSV file first.", "error");
    return;
  }
  if (!state.online) {
    showAlert("Spreadsheet import requires the live server; offline mode supports manual adds.", "warning");
    return;
  }
  const payload = await readSelectedFilePayload(file);
  const strict = document.getElementById("opt-strict-columns").checked;
  const duplicateMode = document.getElementById("opt-update-duplicates").checked ? "update" : "skip";
  const preview = await apiRequest(
    "/students/import/preview",
    { method: "POST", body: JSON.stringify({ ...payload, strict_columns: strict }) },
    30000
  );
  if (preview.needs_mapping) {
    state.pendingUploadPayload = payload;
    renderImportPreview(preview);
    showAlert("Map the columns below to finish importing.", "warning");
    return;
  }
  const res = await apiRequest(
    "/students/import/commit",
    { method: "POST", body: JSON.stringify({ ...payload, duplicate_mode: duplicateMode, strict_columns: strict }) },
    60000
  );
  document.getElementById("import-preview-panel").classList.add("hidden");
  document.getElementById("csv-file-input").value = "";
  document.getElementById("selected-file-label").textContent = "No file selected yet";
  state.pendingUploadPayload = null;
  await refreshData();
  showAlert(`Imported ${res.inserted} new, updated ${res.updated}, skipped ${res.skipped} duplicate(s).`, "success");
}

async function oneClickAllotHalls(fromQuickCard = false) {
  const quickInput = document.getElementById("quick-excel-input");
  const quickFile = fromQuickCard && quickInput ? quickInput.files[0] : null;
  let importMsg = "";

  if (quickFile) {
    if (state.user?.role !== "admin" && state.user?.role !== "staff") {
      throw new Error("Only Admin or Staff accounts can upload student Excel files.");
    }
    if (!state.online) {
      throw new Error("Excel import requires the live server.");
    }
    const payload = await readSelectedFilePayload(quickFile);
    const preview = await apiRequest(
      "/students/import/preview",
      { method: "POST", body: JSON.stringify({ ...payload, strict_columns: false }) },
      30000
    );
    if (preview.needs_mapping) {
      state.pendingUploadPayload = payload;
      switchTab("students");
      renderImportPreview(preview);
      showAlert("Please map your Excel columns once, then click Confirm & Import Rows.", "warning");
      return;
    }
    const comm = await apiRequest(
      "/students/import/commit",
      { method: "POST", body: JSON.stringify({ ...payload, duplicate_mode: "update", strict_columns: false }) },
      60000
    );
    quickInput.value = "";
    importMsg = `Imported ${comm.inserted} new / ${comm.updated} updated student(s). `;
    await refreshData();
  }

  if (!state.students.length) {
    throw new Error("No students found. Attach an Excel/CSV file or add students first.");
  }

  const availableHalls = state.halls.filter((h) => h.status !== "maintenance");
  if (!availableHalls.length) {
    throw new Error("No available exam halls configured. Add at least one hall in Exam Halls first.");
  }

  let scId = Number(
    (fromQuickCard ? document.getElementById("quick-allot-schedule-select")?.value : 0) ||
    state.selectedScheduleId ||
    state.schedules[0]?.id ||
    0
  );

  if (!scId) {
    if (state.user?.role !== "admin" && state.user?.role !== "staff") {
      throw new Error("No exam schedule available. Ask an Admin or Staff coordinator to create one.");
    }
    const today = new Date().toISOString().slice(0, 10);
    if (state.online) {
      const created = await apiRequest("/schedules", {
        method: "POST",
        body: JSON.stringify({
          exam_date: today,
          exam_time: "09:30 AM",
          duration_minutes: 180,
          subject: "Examination Seating Plan",
          exam_type: "Theory",
          branch: "All Branches",
        }),
      });
      scId = created.schedule.id;
    } else {
      const store = getOfflineStore();
      scId = store.nextId++;
      store.schedules.push({
        id: scId,
        exam_date: today,
        exam_time: "09:30 AM",
        duration_minutes: 180,
        subject: "Examination Seating Plan",
        exam_type: "Theory",
        branch: "All Branches",
        plan_outdated: 0,
        eligible_count: store.students.length,
        seated_count: 0,
        overlapping_booked_hall_ids: [],
      });
      saveOfflineStore(store);
    }
    await refreshData();
  }

  const sc = state.schedules.find((s) => s.id === scId);
  const bookedSet = new Set((sc?.overlapping_booked_hall_ids) || []);
  const hallIds = availableHalls.filter((h) => !bookedSet.has(h.id)).map((h) => h.id);
  if (!hallIds.length) {
    throw new Error("All available halls are booked for an overlapping exam.");
  }

  let res;
  if (state.online) {
    res = await apiRequest(
      "/allocate",
      {
        method: "POST",
        body: JSON.stringify({
          schedule_id: scId,
          hall_ids: hallIds,
          anti_cheating: true,
          avoid_diagonal: false,
        }),
      },
      60000
    );
  } else {
    const store = getOfflineStore();
    const chosenHalls = store.halls.filter((h) => hallIds.includes(h.id));
    res = allocateOffline(store.students, chosenHalls, true, false);
    store.allocations = store.allocations.filter((a) => a.schedule_id !== scId).concat(res.allocations.map((a) => ({ ...a, schedule_id: scId })));
    const targetSc = store.schedules.find((s) => s.id === scId);
    if (targetSc) targetSc.seated_count = res.allocations.length;
    saveOfflineStore(store);
  }

  state.selectedScheduleId = scId;
  state.roomsPage = 1;
  state.allocationsPage = 1;
  await refreshData();
  switchTab("seating");
  showAlert(
    `${importMsg}Allotted ${res.stats.assigned} of ${res.stats.total_students} student(s) across ${res.stats.halls_used} hall(s).`,
    res.warnings?.length ? "warning" : "success"
  );
}

/* ---------- CRUD Helpers ---------- */

function startEditStudent(id) {
  const s = state.students.find((x) => x.id === id);
  if (!s) return;
  document.getElementById("student-edit-mode").value = s.id;
  document.getElementById("student-id").value = s.id;
  document.getElementById("student-id").disabled = true;
  document.getElementById("student-name").value = s.name;
  document.getElementById("student-branch").value = s.branch;
  document.getElementById("student-form-title").textContent = `Edit Student (${s.id})`;
  document.getElementById("btn-save-student").textContent = "Save Changes";
  document.getElementById("btn-cancel-student-edit").classList.remove("hidden");
}

function resetStudentForm() {
  document.getElementById("form-add-student").reset();
  document.getElementById("student-edit-mode").value = "";
  document.getElementById("student-id").disabled = false;
  document.getElementById("student-form-title").textContent = "Add Student Manually";
  document.getElementById("btn-save-student").textContent = "Add Student";
  document.getElementById("btn-cancel-student-edit").classList.add("hidden");
}

async function deleteStudent(id) {
  if (!window.confirm(`Delete student '${id}'? Any seat assignment for this student will be removed.`)) return;
  if (state.online) {
    await apiRequest(`/students/${encodeURIComponent(id)}`, { method: "DELETE" });
  } else {
    const store = getOfflineStore();
    store.students = store.students.filter((s) => s.id !== id);
    saveOfflineStore(store);
  }
  await refreshData();
  showAlert(`Removed student ${id}.`, "success");
}

function startEditHall(id) {
  const h = state.halls.find((x) => x.id === id);
  if (!h) return;
  document.getElementById("hall-edit-id").value = String(h.id);
  document.getElementById("hall-room").value = h.room_number;
  document.getElementById("hall-rows").value = h.rows;
  document.getElementById("hall-cols").value = h.columns;
  document.getElementById("hall-room-type").value = h.room_type;
  document.getElementById("hall-status").value = h.status;
  document.getElementById("hall-form-title").textContent = `Edit Hall (${h.room_number})`;
  document.getElementById("btn-save-hall").textContent = "Save Hall";
  document.getElementById("btn-cancel-hall-edit").classList.remove("hidden");
  renderHallMiniPreview();
}

function resetHallForm() {
  document.getElementById("form-add-hall").reset();
  document.getElementById("hall-edit-id").value = "";
  document.getElementById("hall-rows").value = 4;
  document.getElementById("hall-cols").value = 5;
  document.getElementById("hall-form-title").textContent = "Configure Exam Hall";
  document.getElementById("btn-save-hall").textContent = "Add Hall";
  document.getElementById("btn-cancel-hall-edit").classList.add("hidden");
  renderHallMiniPreview();
}

async function deleteHall(id) {
  if (!window.confirm("Delete this exam hall and any seat assignments inside it?")) return;
  if (state.online) {
    await apiRequest(`/halls/${id}`, { method: "DELETE" });
  } else {
    const store = getOfflineStore();
    store.halls = store.halls.filter((h) => h.id !== id);
    saveOfflineStore(store);
  }
  await refreshData();
  showAlert("Exam hall deleted.", "success");
}

function startEditSchedule(id) {
  const sc = state.schedules.find((x) => x.id === id);
  if (!sc) return;
  document.getElementById("schedule-edit-id").value = String(sc.id);
  document.getElementById("schedule-date").value = sc.exam_date;
  document.getElementById("schedule-time").value = sc.exam_time;
  document.getElementById("schedule-duration").value = sc.duration_minutes || 180;
  document.getElementById("schedule-subject").value = sc.subject;
  document.getElementById("schedule-exam-type").value = sc.exam_type;
  document.getElementById("schedule-branch").value = sc.branch;
  document.getElementById("schedule-form-title").textContent = `Edit Schedule`;
  document.getElementById("btn-save-schedule").textContent = "Save Schedule";
  document.getElementById("btn-cancel-schedule-edit").classList.remove("hidden");
}

function resetScheduleForm() {
  document.getElementById("form-add-schedule").reset();
  document.getElementById("schedule-edit-id").value = "";
  document.getElementById("schedule-duration").value = 180;
  document.getElementById("schedule-branch").value = "All Branches";
  document.getElementById("schedule-form-title").textContent = "Create Exam Schedule";
  document.getElementById("btn-save-schedule").textContent = "Create Schedule";
  document.getElementById("btn-cancel-schedule-edit").classList.add("hidden");
}

async function deleteSchedule(id) {
  if (!window.confirm("Delete this exam schedule and its seating plan?")) return;
  if (state.online) {
    await apiRequest(`/schedules/${id}`, { method: "DELETE" });
  } else {
    const store = getOfflineStore();
    store.schedules = store.schedules.filter((s) => s.id !== id);
    saveOfflineStore(store);
  }
  await refreshData();
  showAlert("Schedule deleted.", "success");
}

async function runAllocation() {
  const scId = Number(document.getElementById("allocate-schedule-select").value);
  if (!scId) {
    showAlert("Please create and select an exam schedule first.", "error");
    return;
  }
  const sc = state.schedules.find((s) => s.id === scId);
  if (sc && sc.seated_count > 0) {
    if (!window.confirm(`A seating plan (${sc.seated_count} seats) already exists for '${sc.subject}'. Replace it?`)) {
      return;
    }
  }
  const hallIds = [];
  document.querySelectorAll(".alloc-hall-cb:checked").forEach((cb) => hallIds.push(Number(cb.value)));
  const antiCheating = document.getElementById("anti-cheating-toggle").checked;
  const avoidDiagonal = document.getElementById("avoid-diagonal-toggle").checked;

  let res;
  if (state.online) {
    res = await apiRequest(
      "/allocate",
      {
        method: "POST",
        body: JSON.stringify({
          schedule_id: scId,
          hall_ids: hallIds,
          anti_cheating: antiCheating,
          avoid_diagonal: avoidDiagonal,
        }),
      },
      60000
    );
  } else {
    const store = getOfflineStore();
    const chosenHalls = store.halls.filter((h) => hallIds.includes(h.id));
    res = allocateOffline(store.students, chosenHalls, antiCheating, avoidDiagonal);
    store.allocations = store.allocations.filter((a) => a.schedule_id !== scId).concat(res.allocations.map((a) => ({ ...a, schedule_id: scId })));
    const targetSc = store.schedules.find((s) => s.id === scId);
    if (targetSc) targetSc.seated_count = res.allocations.length;
    saveOfflineStore(store);
  }

  state.selectedScheduleId = scId;
  state.lastAllocationResult = res;
  await refreshData();

  const resultCard = document.getElementById("allocation-result-card");
  resultCard.classList.remove("hidden");
  const warnHtml = (res.warnings || []).map((w) => `<div class="alert alert-warning" style="margin-top:8px;margin-bottom:0;">${escapeHtml(w)}</div>`).join("");
  document.getElementById("allocation-summary").innerHTML = `
    <div>
      <strong>${res.stats.assigned}</strong> of <strong>${res.stats.total_students}</strong> candidates seated across
      <strong>${res.stats.halls_used}</strong> hall(s). Empty seats: <strong>${res.stats.empty_seats}</strong>.
      Adjacency violations: <strong>${res.stats.adjacency_conflicts}</strong>.
    </div>
    ${warnHtml}
  `;

  const unWrap = document.getElementById("unassigned-students-wrap");
  if (res.unassigned && res.unassigned.length) {
    unWrap.classList.remove("hidden");
    document.getElementById("unassigned-tbody").innerHTML = res.unassigned.slice(0, 200).map((u) => `
      <tr>
        <td class="mono">${escapeHtml(u.id)}</td>
        <td>${escapeHtml(u.name)}</td>
        <td>${escapeHtml(u.branch)}</td>
        <td>${escapeHtml(u.reason)}</td>
      </tr>
    `).join("");
  } else {
    unWrap.classList.add("hidden");
  }

  document.getElementById("btn-goto-seating-plan").classList.remove("hidden");
  showAlert(
    res.warnings?.length ? "Allocation completed with warnings — check unseated students." : "Seating plan generated successfully.",
    res.warnings?.length ? "warning" : "success"
  );
}

async function updateUserAccount(uid) {
  const row = document.querySelector(`[data-user-row="${uid}"]`);
  if (!row) return;
  const role = row.querySelector(".user-role-sel").value;
  const student_id = row.querySelector(".user-sid-inp").value.trim();
  const student_id_approved = row.querySelector(".user-approved-cb").checked;
  await apiRequest(`/users/${uid}`, {
    method: "PUT",
    body: JSON.stringify({ role, student_id, student_id_approved }),
  });
  await refreshData();
  showAlert("User account updated.", "success");
}

async function deleteUserAccount(uid) {
  if (!window.confirm("Remove this user account permanently?")) return;
  await apiRequest(`/users/${uid}`, { method: "DELETE" });
  await refreshData();
  showAlert("User account removed.", "success");
}

function exportCsvClient() {
  const scId = Number(document.getElementById("seating-schedule-select").value || state.selectedScheduleId || 0);
  if (state.online) {
    window.location.href = `${API_BASE}/allocations/csv?schedule_id=${encodeURIComponent(scId)}&token=${encodeURIComponent(state.token || "")}`;
    return;
  }
  const rows = state.allocations.filter((a) => !scId || a.schedule_id === scId);
  const lines = [["Room_No", "Seat", "Row", "Col", "Student_ID", "Student_Name", "Branch"]];
  rows.forEach((r) => lines.push([r.room_number, r.seat_label, r.row_num, r.col_num, r.student_id, r.student_name, r.branch]));
  const csv = lines.map((r) => r.map((c) => `"${String(sanitizeCell(c)).replaceAll('"', '""')}"`).join(",")).join("\n");
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `examflow_seating_plan_${scId || "demo"}.csv`;
  a.click();
  URL.revokeObjectURL(url);
}

function exportXlsxClient() {
  const scId = Number(document.getElementById("seating-schedule-select").value || state.selectedScheduleId || 0);
  if (state.online) {
    window.location.href = `${API_BASE}/allocations/xlsx?schedule_id=${encodeURIComponent(scId)}&token=${encodeURIComponent(state.token || "")}`;
    return;
  }
  if (typeof XLSX === "undefined") {
    exportCsvClient();
    return;
  }
  const rows = state.allocations.filter((a) => !scId || a.schedule_id === scId);
  const data = rows.map((r) => ({
    Seat: sanitizeCell(r.seat_label),
    Row: r.row_num,
    Col: r.col_num,
    Student_ID: sanitizeCell(r.student_id),
    Student_Name: sanitizeCell(r.student_name),
    Branch: sanitizeCell(r.branch),
  }));
  const ws = XLSX.utils.json_to_sheet(data);
  const wb = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(wb, ws, "Seating_Plan");
  XLSX.writeFile(wb, `examflow_seating_plan_${scId || "demo"}.xlsx`);
}

/* ---------- Event Wiring ---------- */

function bindEvents() {
  document.querySelectorAll(".auth-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      clearAuthAlert();
      document.querySelectorAll(".auth-tab").forEach((t) => {
        const active = t === btn;
        t.classList.toggle("active", active);
        t.setAttribute("aria-selected", String(active));
      });
      const isLogin = btn.dataset.authTab === "login";
      document.getElementById("form-login").classList.toggle("hidden", !isLogin);
      document.getElementById("form-register").classList.toggle("hidden", isLogin);
    });
  });

  document.querySelectorAll(".toggle-pwd").forEach((btn) => {
    btn.addEventListener("click", () => {
      const inp = document.getElementById(btn.dataset.target);
      const show = inp.type === "password";
      inp.type = show ? "text" : "password";
      btn.textContent = show ? "Hide" : "Show";
    });
  });

  document.getElementById("form-login").addEventListener("submit", (e) => {
    e.preventDefault();
    const btn = document.getElementById("btn-login-submit");
    withButtonLock(btn, async () => {
      await handleLogin(
        document.getElementById("login-email").value.trim(),
        document.getElementById("login-password").value,
        document.getElementById("login-role").value
      );
    }).catch?.(() => {});
  });

  document.querySelectorAll(".demo-role-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.getElementById("login-role").value = btn.dataset.role;
      document.getElementById("login-email").value = btn.dataset.email;
      document.getElementById("login-password").value = btn.dataset.pass;
      handleLogin(btn.dataset.email, btn.dataset.pass, btn.dataset.role).catch((err) => showAuthAlert(err.message, "error"));
    });
  });

  document.getElementById("form-register").addEventListener("submit", (e) => {
    e.preventDefault();
    const btn = document.getElementById("btn-register-submit");
    withButtonLock(btn, async () => {
      await handleRegister(
        document.getElementById("reg-name").value.trim(),
        document.getElementById("reg-email").value.trim(),
        document.getElementById("reg-student-id").value.trim(),
        document.getElementById("reg-password").value,
        document.getElementById("reg-confirm").value
      );
    });
  });

  document.getElementById("btn-logout").addEventListener("click", handleLogout);

  // Navigation & Mobile Drawer
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  document.querySelectorAll("[data-goto], [data-goto-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.goto || btn.dataset.gotoTab));
  });
  document.getElementById("btn-conflicts-pill").addEventListener("click", () => switchTab("reports"));
  document.getElementById("btn-mobile-menu").addEventListener("click", () => {
    document.getElementById("sidebar").classList.add("open");
    document.getElementById("drawer-backdrop").classList.remove("hidden");
  });
  document.getElementById("drawer-backdrop").addEventListener("click", closeDrawer);

  document.getElementById("btn-quick-start").addEventListener("click", () => {
    if (!state.students.length) switchTab("students");
    else if (!state.halls.filter((h) => h.status !== "maintenance").length) switchTab("halls");
    else if (!state.schedules.length) switchTab("schedules");
    else switchTab("allocate");
  });

  document.getElementById("btn-seed-demo").addEventListener("click", (e) => {
    withButtonLock(e.currentTarget, async () => {
      if (state.online) {
        const res = await apiRequest("/seed", { method: "POST", body: JSON.stringify({}) }, 30000);
        await refreshData();
        showAlert(res.message, "success");
      } else {
        const store = getOfflineStore();
        const branches = ["CSE", "ECE", "ME", "CIVIL"];
        for (let i = 1; i <= 100; i++) {
          const id = `2026${branches[i % 4]}${String(i).padStart(3, "0")}`;
          if (!store.students.some((s) => s.id === id)) store.students.push({ id, name: `Student ${i}`, branch: branches[i % 4] });
        }
        saveOfflineStore(store);
        await refreshData();
        showAlert("Offline 100-student demo loaded.", "success");
      }
    });
  });

  // File Drag & Drop + Preview + Commit
  const dropZone = document.getElementById("drop-zone");
  const fileInput = document.getElementById("csv-file-input");
  const setFileLabel = () => {
    const f = fileInput.files[0];
    document.getElementById("selected-file-label").textContent = f ? `${f.name} (${Math.round(f.size / 1024)} KB)` : "No file selected yet";
  };
  dropZone.addEventListener("click", () => fileInput.click());
  dropZone.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); fileInput.click(); } });
  dropZone.addEventListener("dragover", (e) => { e.preventDefault(); dropZone.classList.add("drag-over"); });
  dropZone.addEventListener("dragleave", () => dropZone.classList.remove("drag-over"));
  dropZone.addEventListener("drop", (e) => {
    e.preventDefault();
    dropZone.classList.remove("drag-over");
    if (e.dataTransfer.files.length) {
      fileInput.files = e.dataTransfer.files;
      state.pendingUploadPayload = null;
      setFileLabel();
    }
  });
  fileInput.addEventListener("change", () => { state.pendingUploadPayload = null; setFileLabel(); });

  document.getElementById("btn-direct-import").addEventListener("click", (e) => withButtonLock(e.currentTarget, directImportStudents));
  document.getElementById("btn-preview-import").addEventListener("click", (e) => withButtonLock(e.currentTarget, () => previewStudentImport(null)));
  document.getElementById("btn-one-click-allot").addEventListener("click", (e) => withButtonLock(e.currentTarget, () => oneClickAllotHalls(true)));
  document.getElementById("btn-topbar-quick-allot").addEventListener("click", (e) => withButtonLock(e.currentTarget, () => oneClickAllotHalls(false)));
  document.getElementById("btn-quick-sample-xlsx").addEventListener("click", () => {
    window.location.href = `${API_BASE}/students/template.xlsx`;
  });
  document.getElementById("btn-apply-mapping").addEventListener("click", (e) => withButtonLock(e.currentTarget, () => previewStudentImport({
    id: document.getElementById("map-col-id").value,
    name: document.getElementById("map-col-name").value,
    branch: document.getElementById("map-col-branch").value,
  })));
  document.getElementById("btn-commit-import").addEventListener("click", (e) => withButtonLock(e.currentTarget, commitStudentImport));
  document.getElementById("btn-close-preview").addEventListener("click", () => document.getElementById("import-preview-panel").classList.add("hidden"));
  document.getElementById("btn-download-sample-xlsx").addEventListener("click", () => {
    window.location.href = `${API_BASE}/students/template.xlsx`;
  });

  // Students CRUD
  document.getElementById("form-add-student").addEventListener("submit", (e) => {
    e.preventDefault();
    const btn = document.getElementById("btn-save-student");
    withButtonLock(btn, async () => {
      const editId = document.getElementById("student-edit-mode").value;
      const id = document.getElementById("student-id").value.trim();
      const name = document.getElementById("student-name").value.trim();
      const branch = document.getElementById("student-branch").value.trim().toUpperCase();
      if (!id || !name || !branch) throw new Error("ID, Name, and Branch are required.");

      if (state.online) {
        if (editId) {
          await apiRequest(`/students/${encodeURIComponent(editId)}`, { method: "PUT", body: JSON.stringify({ name, branch }) });
        } else {
          await apiRequest("/students", { method: "POST", body: JSON.stringify({ id, name, branch }) });
        }
      } else {
        const store = getOfflineStore();
        store.students = store.students.filter((s) => s.id !== (editId || id));
        store.students.push({ id: editId || id, name, branch });
        saveOfflineStore(store);
      }
      resetStudentForm();
      await refreshData();
      showAlert(editId ? "Student updated." : "Student added.", "success");
    });
  });
  document.getElementById("btn-cancel-student-edit").addEventListener("click", resetStudentForm);
  document.getElementById("btn-clear-students").addEventListener("click", () => {
    if (!window.confirm("Clear ALL student records and seating plans? This cannot be undone.")) return;
    withButtonLock(document.getElementById("btn-clear-students"), async () => {
      if (state.online) await apiRequest("/students", { method: "DELETE" });
      else { const s = getOfflineStore(); s.students = []; s.allocations = []; saveOfflineStore(s); }
      await refreshData();
      showAlert("All student records cleared.", "warning");
    });
  });
  document.getElementById("student-search").addEventListener("input", () => { state.studentsPage = 1; renderStudents(); });
  document.getElementById("student-branch-filter").addEventListener("change", () => { state.studentsPage = 1; renderStudents(); });

  // Halls CRUD
  document.getElementById("hall-rows").addEventListener("input", renderHallMiniPreview);
  document.getElementById("hall-cols").addEventListener("input", renderHallMiniPreview);
  document.getElementById("form-add-hall").addEventListener("submit", (e) => {
    e.preventDefault();
    withButtonLock(document.getElementById("btn-save-hall"), async () => {
      const editId = document.getElementById("hall-edit-id").value;
      const room_number = document.getElementById("hall-room").value.trim();
      const rows = Number(document.getElementById("hall-rows").value);
      const columns = Number(document.getElementById("hall-cols").value);
      const room_type = document.getElementById("hall-room-type").value;
      const status = document.getElementById("hall-status").value;
      if (!Number.isInteger(rows) || !Number.isInteger(columns) || rows < 1 || rows > 50 || columns < 1 || columns > 50) {
        throw new Error("Rows and Columns must be whole numbers between 1 and 50.");
      }
      if (state.online) {
        if (editId) {
          await apiRequest(`/halls/${editId}`, { method: "PUT", body: JSON.stringify({ room_number, rows, columns, room_type, status }) });
        } else {
          await apiRequest("/halls", { method: "POST", body: JSON.stringify({ room_number, rows, columns, room_type, status }) });
        }
      } else {
        const store = getOfflineStore();
        const hid = editId ? Number(editId) : store.nextId++;
        store.halls = store.halls.filter((h) => h.id !== hid);
        store.halls.push({ id: hid, room_number, rows, columns, total_capacity: rows * columns, room_type, status });
        saveOfflineStore(store);
      }
      resetHallForm();
      await refreshData();
      showAlert("Exam hall saved.", "success");
    });
  });
  document.getElementById("btn-cancel-hall-edit").addEventListener("click", resetHallForm);

  // Schedules CRUD
  document.getElementById("form-add-schedule").addEventListener("submit", (e) => {
    e.preventDefault();
    withButtonLock(document.getElementById("btn-save-schedule"), async () => {
      const editId = document.getElementById("schedule-edit-id").value;
      const payload = {
        exam_date: document.getElementById("schedule-date").value,
        exam_time: document.getElementById("schedule-time").value.trim(),
        duration_minutes: Number(document.getElementById("schedule-duration").value),
        subject: document.getElementById("schedule-subject").value.trim(),
        exam_type: document.getElementById("schedule-exam-type").value,
        branch: document.getElementById("schedule-branch").value.trim() || "All Branches",
      };
      if (state.online) {
        if (editId) await apiRequest(`/schedules/${editId}`, { method: "PUT", body: JSON.stringify(payload) });
        else await apiRequest("/schedules", { method: "POST", body: JSON.stringify(payload) });
      } else {
        const store = getOfflineStore();
        const sid = editId ? Number(editId) : store.nextId++;
        store.schedules = store.schedules.filter((s) => s.id !== sid);
        store.schedules.push({ id: sid, ...payload, plan_outdated: 0, eligible_count: store.students.length, seated_count: 0, overlapping_booked_hall_ids: [] });
        saveOfflineStore(store);
      }
      resetScheduleForm();
      await refreshData();
      showAlert("Exam schedule saved.", "success");
    });
  });
  document.getElementById("btn-cancel-schedule-edit").addEventListener("click", resetScheduleForm);
  document.getElementById("schedule-type-filter").addEventListener("change", renderSchedules);

  // Dashboard + Allocation + Seating Selectors
  document.getElementById("dashboard-schedule-select").addEventListener("change", (e) => {
    state.selectedScheduleId = Number(e.target.value);
    renderDashboard();
  });
  document.getElementById("allocate-schedule-select").addEventListener("change", (e) => {
    state.selectedScheduleId = Number(e.target.value);
    renderAllocationModule();
  });
  document.getElementById("seating-schedule-select").addEventListener("change", (e) => {
    state.selectedScheduleId = Number(e.target.value);
    state.roomsPage = 1;
    state.allocationsPage = 1;
    renderSeatingPlan();
  });

  document.getElementById("btn-select-all-halls").addEventListener("click", () => {
    document.querySelectorAll(".alloc-hall-cb:not(:disabled)").forEach((cb) => { cb.checked = true; });
    updateSelectedCapacity();
  });
  document.getElementById("btn-match-venue-type").addEventListener("click", () => {
    const sc = state.schedules.find((s) => s.id === Number(document.getElementById("allocate-schedule-select").value));
    const preferred = sc?.exam_type === "Lab" ? "Lab" : sc?.exam_type === "Viva" ? "Viva Room" : sc?.exam_type === "Competitive" ? "CBT Center" : "Exam Hall";
    document.querySelectorAll(".alloc-hall-cb:not(:disabled)").forEach((cb) => {
      cb.checked = cb.dataset.type === preferred;
    });
    updateSelectedCapacity();
  });
  document.getElementById("btn-run-allocate").addEventListener("click", (e) => withButtonLock(e.currentTarget, runAllocation));
  document.getElementById("btn-goto-seating-plan").addEventListener("click", () => switchTab("seating"));
  document.getElementById("btn-open-plan-from-result").addEventListener("click", () => switchTab("seating"));
  document.getElementById("allocation-search").addEventListener("input", () => { state.allocationsPage = 1; renderSeatingPlan(); });
  document.getElementById("btn-export-xlsx").addEventListener("click", exportXlsxClient);
  document.getElementById("btn-export-csv").addEventListener("click", exportCsvClient);
  document.getElementById("btn-print-pdf").addEventListener("click", () => window.print());

  // Reports, Backup & Restore
  document.getElementById("btn-refresh-conflicts").addEventListener("click", (e) => withButtonLock(e.currentTarget, refreshData));
  document.getElementById("btn-clear-notifications").addEventListener("click", () => {
    if (!window.confirm("Clear all activity logs?")) return;
    withButtonLock(document.getElementById("btn-clear-notifications"), async () => {
      await apiRequest("/logs", { method: "DELETE" });
      await refreshData();
      showAlert("Logs cleared.", "success");
    });
  });
  document.getElementById("btn-download-backup").addEventListener("click", (e) => withButtonLock(e.currentTarget, async () => {
    const data = await apiRequest("/backup");
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `examflow_backup_${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    URL.revokeObjectURL(url);
  }));
  document.getElementById("backup-file-input").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    try {
      const text = await file.text();
      const parsed = JSON.parse(text);
      if (!Array.isArray(parsed.students) || !Array.isArray(parsed.halls) || !Array.isArray(parsed.schedules)) {
        throw new Error("Invalid backup file structure.");
      }
      if (!window.confirm(`Restore ${parsed.students.length} students, ${parsed.halls.length} halls, and ${parsed.schedules.length} schedules? Current user accounts will be preserved.`)) {
        return;
      }
      const res = await apiRequest("/restore", { method: "POST", body: JSON.stringify(parsed) }, 60000);
      await refreshData();
      showAlert(res.message, "success");
    } catch (err) {
      showAlert(err.message, "error");
    } finally {
      e.target.value = "";
    }
  });
}

document.addEventListener("DOMContentLoaded", async () => {
  bindEvents();
  renderHallMiniPreview();
  await detectBackend();
  await restoreSession();
});
