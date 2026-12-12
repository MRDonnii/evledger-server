const MODES = [
  ["smart", "Billigst"],
  ["solar_cheapest", "Sol + billigst"],
  ["solar", "Kun sol"],
  ["price_cap", "Prisloft"],
  ["now", "Lad nu"],
  ["off", "Pause"],
  ["manual", "Manuel"],
];

let currentUser = null;
let state = null;
let pricesData = null;
let historySummary = null;
let catalog = [];
let ws = null;

const BASE_PATH = location.pathname.replace(/\/+$/, "");

// Read a theme colour (CSS custom property) for canvas drawing.
function cssVar(name) {
  return getComputedStyle(document.documentElement).getPropertyValue(name).trim() || "#94a3b8";
}
function cssRgba(name, alpha) {
  return `rgba(${cssVar(name)}, ${alpha})`;
}
function isLightTheme() {
  return getComputedStyle(document.documentElement).colorScheme.trim() === "light";
}

// Light/dark look: "auto" follows the device, otherwise the user's choice is remembered.
const THEME_ORDER = ["auto", "light", "dark"];
const THEME_TITLES = { auto: "Udseende: følger enheden", light: "Udseende: lyst", dark: "Udseende: mørkt" };
function applyTheme(mode) {
  const root = document.documentElement;
  if (mode === "light" || mode === "dark") root.setAttribute("data-theme", mode);
  else root.removeAttribute("data-theme");
  const btn = document.getElementById("btn-theme");
  if (btn) {
    btn.dataset.mode = mode;
    btn.title = THEME_TITLES[mode] + " (tryk for at skifte)";
  }
  document.dispatchEvent(new CustomEvent("evl-theme-change"));
}
function currentThemeMode() {
  try { const t = localStorage.getItem("evl_theme"); return THEME_ORDER.includes(t) ? t : "auto"; } catch { return "auto"; }
}
applyTheme(currentThemeMode());
document.getElementById("btn-theme")?.addEventListener("click", () => {
  const next = THEME_ORDER[(THEME_ORDER.indexOf(currentThemeMode()) + 1) % THEME_ORDER.length];
  try { localStorage.setItem("evl_theme", next); } catch {}
  applyTheme(next);
});


// --- Plain-Danish display helpers (UI only) ---
function fmtNum(n, digits = 0) {
  const v = Number(n);
  if (!Number.isFinite(v)) return "–";
  const r = Number(v.toFixed(digits));
  return (Object.is(r, -0) ? 0 : r).toLocaleString("da-DK", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}
function fmtKr(n, digits = 2) {
  return `${fmtNum(n, digits)} kr`;
}
function chargerStateLabel(st) {
  return {
    charging: "lader", paused: "på pause", idle: "ledig", disconnected: "ikke tilsluttet", ready: "klar til at lade", starting: "starter", stopping: "stopper", complete: "færdig", completed: "færdig", waiting: "venter", available: "ledig", connected: "bil tilsluttet",
    plugged: "bil tilsluttet", suspended: "venter", finished: "færdig", offline: "ikke forbundet",
    error: "fejl", faulted: "fejl", unavailable: "ikke tilgængelig", unknown: "ukendt",
  }[String(st || "").toLowerCase()] || st || "";
}
function modeLabelDa(m) {
  return { smart: "Smart (billigst)", solar_cheapest: "Sol + billigst", solar: "Kun sol", pv_only: "Kun sol", price_cap: "Prisloft", now: "Lad nu", pause: "Pause", off: "Fra", manual: "Manuel" }[String(m || "").toLowerCase()] || m || "";
}
function driverLabel(d) {
  return { simulator: "simulator", ocpp: "OCPP", zaptec: "Zaptec", easee: "Easee", ha_switch: "Home Assistant", manual: "manuel" }[d] || d || "";
}
function fmtDateDa(iso) {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ""));
  return m ? `${Number(m[3])}.${Number(m[2])}.${m[1]}` : (iso || "");
}
function fmtMonthDa(ym) {
  const m = /^(\d{4})-(\d{2})$/.exec(String(ym || ""));
  if (!m) return ym || "";
  const names = ["januar", "februar", "marts", "april", "maj", "juni", "juli", "august", "september", "oktober", "november", "december"];
  return `${names[Number(m[2]) - 1]} ${m[1]}`;
}
function roleLabel(role) {
  return { admin: "administrator", family: "familie", guest: "gæst", agent: "agent", ha: "Home Assistant" }[role] || role || "";
}
function priceSourceLabel(src) {
  if (!src) return "";
  const [kind, area] = String(src).split(":");
  const names = { energidataservice: "Energi Data Service", stromligning: "Strømligning", ha: "Home Assistant", manual: "Manuel pris", demo: "Eksempelpriser" };
  const areas = { DK1: "Vestdanmark", DK2: "Østdanmark" };
  const name = names[kind] || kind;
  return area ? `${name} · ${areas[area] || area}` : name;
}
function modelLabel(v) {
  const m = (typeof catalog !== "undefined" && Array.isArray(catalog)) ? catalog.find((c) => c.key === v.model_key) : null;
  if (m) return `${m.brand} ${m.name}`;
  if (v.model_key === "tesla_m3_rwd_lfp_60") return "Tesla Model 3 RWD (LFP)";
  return "Elbil";
}

// Ensure all collapsible sections start closed on every page load
function closeAllFolds() {
  document.querySelectorAll("details.evl-fold").forEach((d) => {
    d.open = false;
    d.removeAttribute("open");
  });
}
closeAllFolds();
window.addEventListener("pageshow", closeAllFolds);

function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/** One short message at the bottom of the screen (used when a save or a command fails). */
let _toastTimer = null;
function showToast(text) {
  let el = document.getElementById("evl-toast");
  if (!el) {
    el = document.createElement("div");
    el.id = "evl-toast";
    el.className = "evl-toast";
    el.setAttribute("role", "alert");
    el.addEventListener("click", () => el.classList.remove("show"));
    document.body.appendChild(el);
  }
  el.textContent = text;
  el.classList.add("show");
  clearTimeout(_toastTimer);
  _toastTimer = setTimeout(() => el.classList.remove("show"), 7000);
}

/** A save or command failed: tell the user and put every field back to the stored value. */
function saveFailed(e) {
  const detail = e && e.hasDetail && e.message ? e.message : "";
  showToast(detail ? `Kunne ikke gemme – prøv igen. ${detail}` : "Kunne ikke gemme – prøv igen");
  const a = document.activeElement;
  if (a && a.blur && /^(INPUT|SELECT|TEXTAREA)$/.test(a.tagName)) a.blur();
  if (state) { try { renderDashboard(); renderDevices(); } catch (_) { /* the next refresh redraws */ } }
}
// Every save/command goes through api(); a failure nobody caught shows the message instead of staying silent.
window.addEventListener("unhandledrejection", (ev) => {
  const e = ev.reason;
  if (e && e.isWrite && !e.handled) { ev.preventDefault(); saveFailed(e); }
});

// A time field only blocks redrawing while the user is really editing it. On phones the field keeps focus after the
// time is chosen, so the focus alone must not freeze the cards.
const EDIT_GRACE_MS = 20000;
let _editAt = 0;
let _editBlurTimer = null;
const _isTimeField = (el) => el && el.tagName === "INPUT" && (el.type === "time" || el.type === "datetime-local");
function userIsEditing(root, selector) {
  const a = document.activeElement;
  return Boolean(root && a && root.contains(a) && a.matches(selector) && Date.now() - _editAt < EDIT_GRACE_MS);
}
["focusin", "input", "keydown", "pointerdown"].forEach((t) => document.addEventListener(t, (ev) => {
  if (_isTimeField(ev.target)) _editAt = Date.now();
  if (t === "keydown" && ev.key === "Enter" && _isTimeField(ev.target)) ev.target.blur();
}, true));
document.addEventListener("change", (ev) => {
  const el = ev.target;
  if (!_isTimeField(el)) return;
  _editAt = Date.now();
  clearTimeout(_editBlurTimer);  // the saved value is in; let go of the field shortly after the last change
  _editBlurTimer = setTimeout(() => { if (document.activeElement === el) el.blur(); }, 1200);
});
document.addEventListener("focusout", (ev) => {
  if (_isTimeField(ev.target) && state) setTimeout(() => { try { renderDashboard(); } catch (_) { /* next refresh */ } }, 60);
});

async function api(path, opts = {}) {
  const url = path.startsWith("/") ? `${BASE_PATH}${path}` : path;
  const isWrite = String(opts.method || "GET").toUpperCase() !== "GET";
  let res;
  try {
    res = await fetch(url, {
      headers: { "Content-Type": "application/json", ...(opts.headers || {}) },
      ...opts,
    });
  } catch (netErr) {
    const e = new Error("Ingen forbindelse til serveren.");
    e.isWrite = isWrite;
    e.hasDetail = true;
    throw e;
  }
  if (!res.ok) {
    const err = await res.json().catch(() => ({ detail: res.statusText }));
    const d = err.detail;
    const serverText = d && typeof d === "object" ? d.message : d;
    const e = new Error((typeof serverText === "string" && serverText) || res.statusText);
    e.isWrite = isWrite;
    e.hasDetail = typeof serverText === "string" && Boolean(serverText) && !Array.isArray(d);
    e.status = res.status;
    if (d && typeof d === "object") { e.code = d.code; e.retryAfter = d.retry_after; }
    // Tofaktor udefra: sessionen skal bekræftes med en kode (eller tofaktor mangler helt).
    if (res.status === 401 && (e.code === "mfa_step_up" || e.code === "mfa_setup_required") && !opts.noMfaPrompt) {
      showCodeScreen({ mode: e.code === "mfa_step_up" ? "stepup" : "blocked", message: e.message });
    }
    throw e;
  }
  return res.json();
}

function fmtW(w) {
  if (w == null) return "–";
  return Math.abs(w) >= 1000 ? `${(w / 1000).toFixed(2)} kW` : `${Math.round(w)} W`;
}

/** When the car must be ready, as the plan uses it: the day's own time, the week plan's or the one-time trip's time,
 *  else the car's fixed time. With `day`, the weekday is added when it is more than a day away. */
function readyTime(v, fallback = "07:00", day = false) {
  const d = (v?.active_schedule_label || Object.keys(v?.smart_days || {}).length) && v.deadline ? new Date(v.deadline) : null;
  if (!d || Number.isNaN(d.getTime())) return String(v?.ready_by || fallback).slice(0, 5);
  const t = new Intl.DateTimeFormat("da-DK", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "Europe/Copenhagen" }).format(d).replace(".", ":");
  if (!day || d.getTime() - Date.now() < 24 * 3600e3) return t;
  return `${new Intl.DateTimeFormat("da-DK", { weekday: "short", timeZone: "Europe/Copenhagen" }).format(d)} ${t}`;
}

/** The ready-by time for tomorrow's weekday, for sentences that say "i morgen". Not the next deadline: that may be
 *  today (before the morning time) or a later day (week plan, one-time trip). */
function readyTimeTomorrow(v, fallback = "07:00") {
  const cph = (d, o) => new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Copenhagen", ...o }).format(d);
  const dayOnly = { year: "numeric", month: "2-digit", day: "2-digit" };
  const tomorrow = new Date(Date.now() + 24 * 3600e3);
  const dl = v?.deadline ? new Date(v.deadline) : null;
  if (dl && !Number.isNaN(dl.getTime()) && cph(dl, dayOnly) === cph(tomorrow, dayOnly)) return readyTime(v, fallback);
  const wd = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"].indexOf(cph(tomorrow, { weekday: "short" }));
  const plan = v?.week_plan_enabled ? (v.week_plan || {})[String(wd)] : null;
  const t = (plan && plan.enabled && plan.ready_by) || (v?.smart_days || {})[String(wd)] || v?.ready_by || fallback;
  return String(t).slice(0, 5);
}

/** Smart (billigst): one ready-by time for every day, and optionally another one on single days.
 *  Only shown when it can decide: not under the week plan (it has its own times per day). Under a one-time trip the
 *  trip decides, so a short line says so. */
function smartDaysHtml(v) {
  const mode = String(v.charge_mode || "smart").toLowerCase();
  if (!v.one_time_active && mode === "smart" && v.week_plan_enabled) return "";
  const own = v.smart_days || {}, base = String(v.ready_by || "07:00").slice(0, 5);
  const names = ["Man", "Tirs", "Ons", "Tors", "Fre", "Lør", "Søn"];
  const tripNote = v.one_time_active ? `<div class="muted small">Engangsturen bestemmer, indtil den er overstået.</div>` : "";
  return `<div class="smart-days">
    <div class="sd-head"><strong>🕒 Klar senest – dag for dag</strong>${Object.keys(own).length ? `<button type="button" class="dep-chip" onclick="resetSmartDays('${v.id}')">Samme tid alle dage (${escapeHtml(base)})</button>` : ""}</div>
    ${tripNote}
    <div class="sd-grid">${names.map((n, i) => `<label class="sd-day ${own[i] ? "own" : ""}"><span>${n}</span><input type="time" class="dep-time-input" aria-label="Klar senest ${n}" value="${escapeHtml(own[i] || base)}" onchange="setSmartDay('${v.id}', ${i}, this.value)" /></label>`).join("")}</div>
    <div class="muted small">Bilen lader i de billigste timer og er klar til den tid, der står på dagen. Tømmer du en dag, bruges standardtiden.</div>
  </div>`;
}
// Saves of the per-day times go one at a time and always carry the whole current map, so two quick changes
// cannot overwrite each other.
const _smartDaySaves = {};
function saveSmartDays(vid, map) {
  const job = _smartDaySaves[vid] || (_smartDaySaves[vid] = { map, busy: false });
  job.map = map;
  if (job.busy) return Promise.resolve();  // the running save picks up the newest map when it is done
  job.busy = true;
  return (async () => {
    let failure = null;
    try {
      let sent;
      do {
        sent = job.map;
        await api(`/api/vehicles/${vid}`, { method: "PATCH", body: JSON.stringify({ smart_days: sent }) });
      } while (sent !== job.map);
    } catch (e) { failure = e; }
    delete _smartDaySaves[vid];
    try { await refreshAll(); } catch (_) { /* the next refresh redraws */ }
    if (failure) throw failure;
  })();
}
window.setSmartDay = (vid, day, value) => {
  const v = state?.vehicles?.[vid];
  if (!v) return Promise.resolve();
  const days = { ...(_smartDaySaves[vid]?.map || v.smart_days || {}) };
  const t = String(value || "").slice(0, 5);
  // An empty field or the standard time clears the day's own time (back to the standard time).
  if (!t || t === String(v.ready_by || "07:00").slice(0, 5)) delete days[day]; else days[day] = t;
  return saveSmartDays(vid, days);
};
window.resetSmartDays = (vid) => saveSmartDays(vid, {});

function fmtTime(iso) {
  if (!iso) return "–";
  const d = new Date(iso);
  return d.toLocaleTimeString("da-DK", { hour: "2-digit", minute: "2-digit" });
}

async function init() {
  const me = await api("/api/auth/me");
  if (!me.user && me.mfa) {
    showCodeScreen({ mode: me.mfa.code === "mfa_step_up" ? "stepup" : "blocked", message: me.mfa.message });
    return;
  }
  if (!me.user) {
    showAuth(me.setup_required);
    return;
  }
  currentUser = me.user;
  startApp();
}

function showAuth(isSetup) {
  document.getElementById("auth-screen").classList.remove("hidden");
  document.getElementById("app").classList.add("hidden");
  document.getElementById("auth-form").classList.remove("hidden");
  document.getElementById("auth-code-form").classList.add("hidden");
  document.getElementById("auth-title").textContent = isSetup ? "Opret administrator" : "Log ind";
  document.getElementById("auth-subtitle").textContent = isSetup
    ? "Første opstart — vælg brugernavn og adgangskode til EV Ledger Server"
    : "Log ind på EV Ledger Server";
  document.getElementById("auth-btn").textContent = isSetup ? "Opret & fortsæt" : "Log ind";
  document.getElementById("auth-name-wrap").classList.toggle("hidden", !isSetup);

  document.getElementById("auth-form").onsubmit = async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("auth-err");
    errEl.classList.add("hidden");
    try {
      const payload = {
        username: document.getElementById("auth-user").value,
        password: document.getElementById("auth-pass").value,
      };
      if (isSetup) payload.display_name = document.getElementById("auth-display").value;
      const res = await api(isSetup ? "/api/auth/setup" : "/api/auth/login", {
        method: "POST",
        body: JSON.stringify(payload),
        noMfaPrompt: true,
      });
      if (res.mfa_required) {
        showCodeScreen({ mode: "login", ticket: res.ticket });
        return;
      }
      currentUser = res.user;
      startApp();
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
    }
  };
}

// Trin 2 af login udefra (mode "login"), bekræftelse af en session lavet hjemmefra ("stepup"),
// eller besked om at tofaktor skal slås til hjemmefra ("blocked").
let _codeScreenOpen = false;
function showCodeScreen({ mode, ticket = "", message = "" }) {
  if (_codeScreenOpen && mode !== "login") return;
  _codeScreenOpen = true;
  document.getElementById("auth-screen").classList.remove("hidden");
  document.getElementById("app").classList.add("hidden");
  document.getElementById("auth-form").classList.add("hidden");
  const form = document.getElementById("auth-code-form");
  form.classList.remove("hidden");
  const blocked = mode === "blocked";
  document.getElementById("auth-title").textContent = blocked ? "Tofaktor mangler" : "Bekræft at det er dig";
  document.getElementById("auth-subtitle").textContent = blocked ? "" : "Ekstra sikkerhed, fordi du er på EV Ledger udefra";
  const text = document.getElementById("auth-code-text");
  text.textContent = blocked
    ? (message || "Tofaktor kræves udefra – slå det til hjemmefra under Indstillinger → Sikkerhed.")
    : "Du logger ind udefra. Skriv koden fra din godkender-app (fx Google Authenticator eller Microsoft Authenticator).";
  text.classList.toggle("error", blocked);
  text.classList.toggle("muted", !blocked);
  form.querySelectorAll("label, p.small, #auth-code-btn").forEach((el) => el.classList.toggle("hidden", blocked));
  const input = document.getElementById("auth-code");
  input.required = !blocked;
  input.value = "";
  const errEl = document.getElementById("auth-code-err");
  errEl.classList.add("hidden");
  const back = document.getElementById("auth-code-back");
  back.textContent = mode === "login" ? "Tilbage" : "Log ud";
  back.onclick = async () => {
    _codeScreenOpen = false;
    if (mode !== "login") await api("/api/auth/logout", { method: "POST", noMfaPrompt: true }).catch(() => {});
    showAuth(false);
  };
  if (!blocked) setTimeout(() => input.focus(), 50);
  form.onsubmit = async (e) => {
    e.preventDefault();
    if (blocked) return;
    errEl.classList.add("hidden");
    const btn = document.getElementById("auth-code-btn");
    btn.disabled = true;
    try {
      const code = input.value.trim();
      if (mode === "login") {
        const res = await api("/api/auth/login/code", { method: "POST", body: JSON.stringify({ ticket, code }), noMfaPrompt: true });
        currentUser = res.user;
        _codeScreenOpen = false;
        startApp();
      } else {
        await api("/api/auth/step-up", { method: "POST", body: JSON.stringify({ code }), noMfaPrompt: true });
        location.reload();
      }
    } catch (err) {
      errEl.textContent = err.message;
      errEl.classList.remove("hidden");
      if (err.code === "mfa_ticket_expired") setTimeout(() => { _codeScreenOpen = false; showAuth(false); }, 1800);
      input.select();
    } finally {
      btn.disabled = false;
    }
  };
}

async function startApp() {
  document.getElementById("auth-screen").classList.add("hidden");
  document.getElementById("app").classList.remove("hidden");
  document.getElementById("user-badge").textContent = `${currentUser.display_name || currentUser.username} (${roleLabel(currentUser.role)})`;
  const isAdmin = currentUser.role === "admin";
  document.querySelectorAll(".admin-only").forEach((el) => el.classList.toggle("hidden", !isAdmin));
  setupPush();
  // Alle har Indstillinger → Beskeder og Sikkerhed (pr. bruger); resten af Indstillinger er kun for admin.
  if (!isAdmin) document.querySelector('#settings-subnav .subtab[data-sub="beskeder"]')?.click();

  catalog = await api("/api/catalog");
  const modelSel = document.getElementById("v-model");
  modelSel.innerHTML = catalog.map((m) => `<option value="${m.key}">${m.brand} — ${m.name} (${m.chemistry.toUpperCase()})</option>`).join("");

  document.getElementById("ocpp-url-pill").textContent = `ws://${location.hostname}:8887/ocpp/<id>`;
  setupNav();
  setupForms();
  document.getElementById("btn-selftest")?.addEventListener("click", () => runSelfTest("selftest-result", "btn-selftest"));
  await refreshAll();
  connectWs();
}

function closeMobileSubmenu() {
  document.getElementById("mob-sub-sheet")?.classList.add("hidden");
  document.getElementById("mob-sub-backdrop")?.classList.add("hidden");
}

function openMobileSubmenu(tab) {
  const sheet = document.getElementById("mob-sub-sheet");
  const backdrop = document.getElementById("mob-sub-backdrop");
  if (!sheet || !backdrop) return;
  const cfg = {
    sessions: { title: "Regnskab", ico: "📊", sel: "#history-subnav .subtab", activeCls: "active" },
    settings: { title: "Indstillinger", ico: "⚙️", sel: "#settings-subnav .subtab:not(.hidden)", activeCls: "active" },
    catalog: { title: "Katalog", ico: "📚", sel: "#cat-subtabs button", activeCls: "primary" },
  }[tab];
  if (!cfg) { closeMobileSubmenu(); return; }
  const items = [...document.querySelectorAll(cfg.sel)].filter((el) => !el.classList.contains("hidden"));
  if (!items.length) { closeMobileSubmenu(); return; }
  sheet.innerHTML = `<div class="mob-sub-head"><span class="mob-sub-title"><span>${cfg.ico}</span><span>${cfg.title}</span></span><button type="button" class="mob-sub-close" aria-label="Luk">✕</button></div>` + items.map((el, i) => {
    const isAct = el.classList.contains(cfg.activeCls);
    const raw = el.textContent.trim();
    const sp = raw.indexOf(" ");
    const ico = sp > 0 && sp <= 4 ? raw.slice(0, sp) : cfg.ico;
    const lbl = sp > 0 && sp <= 4 ? raw.slice(sp + 1).trim() : raw;
    return `<button type="button" class="mob-sub-item${isAct ? " active" : ""}" data-sub-idx="${i}"><span class="mob-sub-ico">${ico}</span><span class="mob-sub-lbl">${escapeHtml(lbl)}</span></button>`;
  }).join("");
  sheet.querySelector(".mob-sub-close")?.addEventListener("click", closeMobileSubmenu);
  sheet.querySelectorAll(".mob-sub-item").forEach((b) => {
    b.onclick = () => {
      const idx = Number(b.dataset.subIdx);
      items[idx]?.click();
      closeMobileSubmenu();
      window.scrollTo({ top: 0, behavior: "smooth" });
    };
  });
  sheet.classList.remove("hidden");
  backdrop.classList.remove("hidden");
}

// På mobil er menuen en svævende bjælke i bunden (position: fixed). Sidder den inde i den klæbende topbjælke,
// kan nogle browsere (bl.a. iPhone-appen på hjemmeskærmen) lægge den i/under topbjælken og klippe den væk.
// Derfor flyttes den ud som eget element under #app på mobil og tilbage i topbjælken på computer.
function placeNavForViewport() {
  const nav = document.getElementById("nav-tabs");
  const header = document.querySelector("#app > header.topbar");
  const app = document.getElementById("app");
  if (!nav || !header || !app) return;
  const mob = window.matchMedia("(max-width: 720px)").matches;
  if (mob && nav.parentElement !== app) {
    app.appendChild(nav);
  } else if (!mob && nav.parentElement !== header) {
    header.insertBefore(nav, header.querySelector(".topbar-right"));
  }
}

function setupNav() {
  placeNavForViewport();
  window.matchMedia("(max-width: 720px)").addEventListener?.("change", placeNavForViewport);
  document.getElementById("mob-sub-backdrop")?.addEventListener("click", closeMobileSubmenu);
  document.querySelectorAll("#nav-tabs .tab").forEach((btn) => {
    btn.onclick = () => {
      const tab = btn.dataset.tab;
      const isMob = window.innerWidth <= 720;
      const sheet = document.getElementById("mob-sub-sheet");
      const wasActive = btn.classList.contains("active");
      const hasSub = tab === "sessions" || tab === "settings" || tab === "catalog";

      if (isMob && hasSub && wasActive && sheet && !sheet.classList.contains("hidden")) {
        closeMobileSubmenu();
        return;
      }

      document.querySelectorAll("#nav-tabs .tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
      document.getElementById(`tab-${tab}`).classList.remove("hidden");
      if (tab === "map") loadMapTab();
      if (tab === "sessions") loadSessions();
      if (tab === "settings") {
        loadSettings();
        const activeSub = document.querySelector("#settings-subnav .subtab.active");
        if (currentUser.role !== "admin" && (!activeSub || activeSub.classList.contains("admin-only"))) {
          document.querySelector('#settings-subnav .subtab[data-sub="beskeder"]')?.click();
        } else if (activeSub?.dataset.sub === "security") loadSecurity();
        else if (activeSub?.dataset.sub === "beskeder") loadPushSettings();
      }

      if (isMob && hasSub) {
        openMobileSubmenu(tab);
      } else {
        closeMobileSubmenu();
      }
    };
  });
  document.getElementById("btn-logout").onclick = async () => {
    await api("/api/auth/logout", { method: "POST" });
    location.reload();
  };
}

function connectWs() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  ws = new WebSocket(`${proto}//${location.host}${BASE_PATH}/ws`);
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "state") {
      state = msg.data;
      renderDashboard();
      renderDevices();
      loadChecks(false);
    }
  };
  ws.onclose = () => setTimeout(connectWs, 4000);
}

async function refreshAll() {
  const [st, pr, hs] = await Promise.all([
    api("/api/state"),
    api("/api/prices"),
    api("/api/history/summary").catch(() => null),
    loadChecks(true),
  ]);
  state = st;
  pricesData = pr;
  if (hs) historySummary = hs;
  renderDashboard();
  renderDevices();
}

function renderDashboard() {
  if (!state) return;
  renderPlanReady();
  focusCheapFillFromUrl();
  const s = state.site || {};
  document.getElementById("pill-price").textContent = state.price_now != null ? `${fmtKr(state.price_now)}/kWh` : "–";
  document.getElementById("pill-co2").textContent = state.co2_now != null ? `${Math.round(state.co2_now)} g CO₂` : "– g CO₂";

  const hasSolar = s.has_solar !== false && (s.has_solar === true || Number(s.pv_w || 0) > 5);
  const hasBattery = s.has_battery === true || s.battery_soc != null;
  const cardSolar = document.getElementById("card-solar");
  const cardBatt = document.getElementById("card-battery");
  const cardsWrap = document.getElementById("energy-cards");
  if (cardSolar) cardSolar.classList.toggle("hidden", !hasSolar);
  if (cardBatt) cardBatt.classList.toggle("hidden", !hasBattery);
  if (cardsWrap) {
    const visibleCnt = 2 + (hasSolar ? 1 : 0) + (hasBattery ? 1 : 0);
    cardsWrap.className = visibleCnt <= 2 ? "grid-2" : "grid-4";
  }

  document.getElementById("val-pv").textContent = fmtW(s.pv_w || 0);
  document.getElementById("sub-surplus").textContent = `Overskud: ${fmtW(s.surplus_w || 0)} · Til bil: ${fmtW(s.sun_to_car_w || 0)}`;
  document.getElementById("val-house").textContent = fmtW(s.house_w || 0);
  document.getElementById("sub-phases").textContent = s.phase_a ? `L1/L2/L3: ${s.phase_a.join(" / ")} A` : "Faser: –";
  document.getElementById("val-batt").textContent = s.battery_soc != null ? `${Math.round(s.battery_soc)} %` : "Ingen";
  document.getElementById("sub-batt-w").textContent = (s.battery_w != null ? fmtW(s.battery_w) : "–") + (s.battery_grid_locked ? " · 🔒 Net-lås" : "");
  document.getElementById("val-grid").textContent = fmtW(s.grid_w);
  document.getElementById("sub-grid-dir").textContent = s.grid_w == null ? "Offline" : (s.grid_w < 0 ? "Eksporterer til net" : "Importerer fra net");

  const ha = state.ha || { configured: false, connected: false, message: "Selvstændig drift" };
  applyHaMode(ha);
  renderEnergyFlow(s);

  const grid = document.getElementById("chargers-grid");
  const chargers = Object.values(state.chargers || {});
  const vehicles = state.vehicles || {};
  const gridHtml = chargers.map((ch) => {
    const v = vehicles[ch.active_vehicle_id] || Object.values(vehicles)[0];
    const soc = v ? Math.round(v.soc || 0) : 0;
    const isCharging = ch.state === "charging";
    const isPlugged = ch.state !== "disconnected";
    const chemBadge = v ? `<span class="pill ${v.chemistry === "lfp" ? "blue" : "warn"}">${v.chemistry.toUpperCase()}</span>` : "";
    const lfpBadge = v && v.lfp_calibration_due ? `<span class="pill warn">LFP 100% kalibrering</span>` : "";
    const fuseBadge = ch.fuse_throttled ? `<span class="pill warn">Hovedsikring: maks ${ch.fuse_limit_a} A</span>` : `<span class="pill">Sikring: ${ch.main_fuse_a} A</span>`;
    const explainCls = isCharging ? (ch.status === "solar_charging" ? "solar" : "charging") : (ch.status === "fuse_overload_protection" ? "warn" : "");
    const carColor = (v && v.color) || "#e2e8f0";
    const bodyStyle = (v && v.body_style) || "sedan";
    return `
      <div class="card">
        <div class="card-head">
          <h2>⚡ ${escapeHtml(ch.name)}</h2>
          <div style="display:flex;gap:.35rem;flex-wrap:wrap">${chemBadge}${lfpBadge}${fuseBadge}</div>
        </div>
        <div class="muted small">Bil: <strong>${v ? escapeHtml(v.name) : "Ingen"}</strong> · Lader: <strong>${escapeHtml(chargerStateLabel(ch.state))}</strong> (${fmtW(ch.power_w)} · ${ch.current_a} A · ${ch.active_phases || ch.phases}P)</div>

        <div class="explain-box ${explainCls}">
          ${isCharging ? `<span class="pulse-dot"></span>` : `<span>ℹ️</span>`}
          <span>${escapeHtml(ch.status_explain || ch.status)}</span>
        </div>

        ${v ? `
          <div class="car-stage ${isCharging ? "is-charging" : ""}">
            <img src="${escapeHtml(v.resolved_image_url || v.image_url || v.default_image_url || "/static/cars/generic_sedan.svg")}" onerror="this.onerror=null;this.src=this.dataset.fb" data-fb="${escapeHtml(v.default_image_url || "/static/cars/generic_sedan.svg")}" alt="${escapeHtml(v.name)}" class="car-photo" />
          </div>
          ${renderBatteryBar(ch, v, soc, isCharging, isPlugged)}
          <div class="car-customizer" style="margin-top:8px">
            <div class="body-pills">
              ${v.active_schedule_label ? `<button type="button" class="body-pill active" onclick="openWeekScheduleTab()" title="Klik for at redigere ugeplanen">📅 ${escapeHtml(v.active_schedule_label)}</button>` : `<button type="button" class="body-pill" onclick="openWeekScheduleTab()">📅 Opsæt ugeplan</button>`}
              <label class="body-pill ${v.image_url ? "active" : ""}" style="cursor:pointer" title="Upload eget bilbillede (PNG/JPG/WEBP)">📷 ${v.image_url ? "Skift bilfoto" : "Tilføj eget bilfoto"}<input type="file" accept="image/*" style="display:none" onchange="uploadCarPhoto('${v.id}', this)" /></label>
              ${v.image_url ? `<button type="button" class="body-pill" onclick="updateVehicleField('${v.id}', {image_url:''})">✕ Fjern foto</button>` : ""}
            </div>
          </div>
          <div class="mode-row">
            ${getVisibleModes(hasSolar).map(([k, ico, lbl]) => {
              const isAct = v.charge_mode === k;
              const isConf = pendingModeConfirm && pendingModeConfirm.vid === v.id && pendingModeConfirm.mode === k;
              return `
                <button type="button" class="mode-btn ${isAct ? "active" : ""} ${isConf ? "confirming" : ""}" onclick="armOrSetMode('${v.id}','${k}', ${isAct})">
                  <span class="m-ico">${isConf ? "⚡" : ico}</span>
                  <span class="m-lbl">${isConf ? "Tryk igen" : lbl}${modeStar(v, k)}</span>
                  <span class="m-sub">${isConf ? "Bekræft (5s)" : (isAct ? "Aktiv nu" : "")}</span>
                  ${isConf ? `<span class="m-bar"></span>` : ""}
                </button>`;
            }).join("")}
          </div>
          <div class="goal-section">
            <div class="goal-sec-head">
              <div class="goal-sec-title">🎚️ Visuelle batteri-zoner (oversigt)</div>
              <div class="goal-sec-desc">Se med ét blik hvordan EV Ledger behandler hele batteriet fra 0–100 % (den hvide streg er din nuværende SoC på ${Math.round(v.soc || 0)} %).</div>
            </div>
            ${(() => {
              const curS = Math.max(0, Math.min(100, Math.round(v.soc || 0)));
              const minS = Math.max(0, Math.min(50, Math.round(v.min_soc || 20)));
              const tgtS = Math.max(minS, Math.min(100, Math.round(v.target_soc || 80)));
              const bonS = Math.max(tgtS, Math.min(100, Math.round(v.bonus_soc || tgtS)));
              return `
                <div style="position:relative;height:26px;border-radius:10px;overflow:hidden;background:rgba(148,163,184,.16);display:flex;border:1px solid rgba(148,163,184,.25)">
                  <div style="width:${minS}%;background:linear-gradient(90deg,#ef4444,#f59e0b);display:flex;align-items:center;justify-content:center;font-size:10px;font-weight:800;color:var(--tx-fff);overflow:hidden" title="0–${minS}%: Nød-ladning straks">🚨 ${minS}%</div>
                  <div style="width:${Math.max(0, tgtS - minS)}%;background:linear-gradient(90deg,#16a34a,#22c55e);display:flex;align-items:center;justify-content:center;font-size:10px;font-weight:800;color:var(--tx-fff);overflow:hidden" title="${minS}–${tgtS}%: Smart billigst / ugeplan">⚡ ${tgtS}%</div>
                  ${bonS > tgtS ? `<div style="width:${bonS - tgtS}%;background:linear-gradient(90deg,#0284c7,#38bdf8);display:flex;align-items:center;justify-content:center;font-size:10px;font-weight:800;color:var(--tx-fff);overflow:hidden" title="${tgtS}–${bonS}%: Bonus ved prisloft / sol">💸 ${bonS}%</div>` : ""}
                  <div style="position:absolute;top:0;bottom:0;left:${curS}%;width:3px;background:#ffffff;box-shadow:0 0 8px #fff;transform:translateX(-50%)" title="Nuværende batteri: ${curS} %"></div>
                </div>
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-top:6px;font-size:11px;color:var(--tx-94a3b8)">
                  <span>🚨 0–${minS}% Nød-straks · ⚡ ${minS}–${tgtS}% Billigst${bonS > tgtS ? ` · 💸 ${tgtS}–${bonS}% Prisloft/Sol` : ""}${v.taper_extra_min ? ` · 📊 BMS-tapering +${v.taper_extra_min} min` : ""}</span>
                  <div style="display:flex;gap:4px;align-items:center">
                    <span>Bonus-loft:</span>
                    ${[80, 90, 100].map((b) => `<button type="button" class="dep-chip ${bonS === b ? "active" : ""}" style="padding:2px 7px;font-size:10.5px" onclick="updateVehicleField('${v.id}', {bonus_soc:${b}})">${b}%</button>`).join("")}
                    <span style="margin-left:6px">Prioritet:</span>
                    ${[1, 2, 3].map((pr) => `<button type="button" class="dep-chip ${Number(v.priority || 1) === pr ? "active" : ""}" style="padding:2px 7px;font-size:10.5px" onclick="updateVehicleField('${v.id}', {priority:${pr}})">P${pr}</button>`).join("")}
                  </div>
                </div>
                <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin-top:6px;font-size:11px;color:var(--tx-94a3b8)">
                  <span>Beskeder:</span>
                  ${[["notify_morning_receipt", "🌅 Morgenkvittering"], ["notify_evening_warning", "🌙 Advarsel om aftenen"], ["notify_cheap_fill", "🐷 Billig strøm"]].map(([k, lbl]) => { const on = !(v[k] === 0 || v[k] === false); return `<button type="button" class="dep-chip ${on ? "active" : ""}" style="padding:2px 7px;font-size:10.5px" title="${on ? "Slået til – tryk for at slå fra" : "Slået fra – tryk for at slå til"}" onclick="updateVehicleField('${v.id}', {${k}:${on ? "false" : "true"}})">${lbl} ${on ? "til" : "fra"}</button>`; }).join("")}
                </div>
              `;
            })()}
          </div>

          <div class="goal-section">
            <div class="goal-sec-head">
              <div class="goal-sec-title">🎯 1. Dagligt mål &amp; afgangstid</div>
              <div class="goal-sec-desc">Vælg hvor fuldt batteriet skal lades op, og hvornår bilen normalt skal være klar til at køre.</div>
            </div>
            <div class="departure-box">
              <div class="dep-card">
                <div class="dep-head">
                  <span class="dep-label">🔋 Mål-batteri</span>
                  <span class="dep-val" style="color:var(--tx-facc15)">${Math.round(v.target_soc)} %</span>
                </div>
                <div class="dep-help">Hvor mange procent bilen skal lades op til ved normal opladning.</div>
                <input type="range" min="30" max="100" step="5" value="${v.target_soc}" onchange="updateVehicleField('${v.id}', {target_soc: Number(this.value)})" />
                <div class="dep-presets">
                  ${[60, 80, 90, 100].map((p) => `<button type="button" class="dep-chip ${Math.round(v.target_soc) === p ? "active" : ""}" onclick="updateVehicleField('${v.id}', {target_soc:${p}})">${p}%</button>`).join("")}
                </div>
                ${renderSocGuide(v)}
              </div>

              <div class="dep-card">
                <div class="dep-head">
                  <span class="dep-label">🕒 Klar senest</span>
                  <span class="dep-val" style="color:var(--tx-38bdf8)">${readyTime(v, "07:00", true)}</span>
                </div>
                <div class="dep-help">Tidspunktet bilen skal være færdigladet til — EV Ledger finder de billigste timer inden da.</div>
                ${v.active_schedule_label ? `
                  <div class="muted small" style="margin-bottom:8px">📅 ${v.one_time_active ? "Styres af engangsturen" : "Styres af ugeplanen"}: <strong style="color:var(--tx-e0f2fe)">${escapeHtml(v.active_schedule_label)}</strong></div>
                  <div class="dep-presets"><button type="button" class="dep-chip active" onclick="openWeekScheduleTab()">📅 Åbn ugeplanen</button></div>
                ` : `
                  <input type="time" class="dep-time-input" value="${v.ready_by}" onchange="updateVehicleField('${v.id}', {ready_by: this.value})" />
                  <div class="dep-presets">
                    ${["06:30", "07:00", "08:00", "09:00"].map((t) => `<button type="button" class="dep-chip ${v.ready_by === t ? "active" : ""}" onclick="updateVehicleField('${v.id}', {ready_by:'${t}'})">${t}</button>`).join("")}
                    <button type="button" class="dep-chip" onclick="openWeekScheduleTab()">📅 Ugeplan</button>
                  </div>
                  ${smartDaysHtml(v)}
                `}
              </div>
            </div>
          </div>

          <div class="goal-section">
            <div class="goal-sec-head">
              <div class="goal-sec-title">🧠 2. Lade-strategi (hvornår skal den lade?)</div>
              <div class="goal-sec-desc">Vælg om bilen skal lades op hver nat, eller automatisk vente til ugens billigste strøm ud fra din pendlerrute og vejrudsigten.</div>
            </div>
            <div class="strat-grid">
              <button type="button" class="strat-card ${(v.plan_strategy || "daily") === "daily" ? "active" : ""}" onclick="updateVehicleField('${v.id}', {plan_strategy:'daily'})">
                <div class="strat-card-top"><span>🕒 Daglig klar-tid</span>${(v.plan_strategy || "daily") === "daily" ? `<span class="strat-card-badge">Valgt</span>` : ""}</div>
                <div class="strat-card-desc">Lader hver nat i de billigste timer, så bilen altid er klar til næste afgangstid.</div>
              </button>
              <button type="button" class="strat-card ${v.plan_strategy === "week_safe" ? "active" : ""}" onclick="updateVehicleField('${v.id}', {plan_strategy:'week_safe'})">
                <div class="strat-card-top"><span>🛡️ Uge-Tryg</span>${v.plan_strategy === "week_safe" ? `<span class="strat-card-badge">Valgt</span>` : ""}</div>
                <div class="strat-card-desc">Venter automatisk til ugens billigste nat, så længe batteriet holder sig over 35 % i reserve.</div>
              </button>
              <button type="button" class="strat-card ${v.plan_strategy === "week_cheapest" ? "active" : ""}" onclick="updateVehicleField('${v.id}', {plan_strategy:'week_cheapest'})">
                <div class="strat-card-top"><span>⭐ Uge-Billigst</span>${v.plan_strategy === "week_cheapest" ? `<span class="strat-card-badge">Valgt</span>` : ""}</div>
                <div class="strat-card-desc">Maksimer besparelsen — venter til ugens absolut billigste nat (ned til dit nød-minimum).</div>
              </button>
            </div>
            ${v.deferred_reason ? `<div class="muted small" style="margin-top:8px;color:var(--tx-7dd3fc)">${escapeHtml(v.deferred_reason)}</div>` : ""}
          </div>

          <div class="goal-section">
            <div class="goal-sec-head">
              <div class="goal-sec-title">🛡️ 3. Sikkerhed &amp; særregler (valgfri)</div>
              <div class="goal-sec-desc">Ekstra regler der kun griber ind ved lavt batteri, ekstremt billig strøm eller en enkeltstående langtur.</div>
            </div>
            <div class="rules-grid">
              <div class="dep-card">
                <div class="dep-head">
                  <span class="dep-label">🚨 Nød-minimum</span>
                  <span class="dep-val" style="color:var(--tx-fbbf24)">${Math.round(v.min_soc || 20)} %</span>
                </div>
                <div class="dep-help">Sikkerhedsnet: Er batteriet under denne grænse, lader bilen <strong>straks</strong> op hertil uanset elprisen.</div>
                <div class="dep-presets">
                  ${[10, 15, 20, 25, 30].map((m) => `<button type="button" class="dep-chip ${Math.round(v.min_soc || 20) === m ? "active" : ""}" onclick="updateVehicleField('${v.id}', {min_soc:${m}})">${m} %</button>`).join("")}
                </div>
              </div>

              <div class="dep-card">
                <div class="dep-head">
                  <span class="dep-label">💸 Prisloft (billig strøm)</span>
                  <span class="dep-val" style="color:var(--tx-4ade80)">${v.cheap_price_limit != null ? Number(v.cheap_price_limit).toFixed(2).replace(".", ",") + " kr" : "Fra"}</span>
                </div>
                <div class="dep-help">Bonus-opladning: Falder elprisen under dette beløb (fx gratis/negativ strøm), fylder den straks op til dit mål.</div>
                <div class="dep-presets">
                  <button type="button" class="dep-chip ${v.cheap_price_limit == null ? "active" : ""}" onclick="updateVehicleField('${v.id}', {cheap_price_limit:null})">Fra</button>
                  ${[0.0, 0.5, 0.8, 1.2].map((p) => `<button type="button" class="dep-chip ${v.cheap_price_limit != null && Math.abs(Number(v.cheap_price_limit) - p) < 0.01 ? "active" : ""}" onclick="updateVehicleField('${v.id}', {cheap_price_limit:${p}})">${p.toFixed(2).replace(".", ",")} kr</button>`).join("")}
                </div>
              </div>

              <div class="dep-card">
                <div class="dep-head">
                  <span class="dep-label">🚀 Engangs-langtur</span>
                  <span class="dep-val" style="color:var(--tx-a78bfa)">${v.one_time_active ? `${Math.round(v.one_time_target_soc || 100)} %` : "Ingen"}</span>
                </div>
                <div class="dep-help">Skal du på tur en enkelt dag? Overtrumfer midlertidigt ugeplanen og nulstilles automatisk bagefter.</div>
                ${v.one_time_active ? `
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                    <div class="small" style="color:var(--tx-e9d5ff)"><strong>${escapeHtml(v.active_schedule_label || v.one_time_deadline)}</strong></div>
                    <button type="button" class="dep-chip" style="border-color:rgba(248,113,113,.5);color:var(--tx-fca5a5)" onclick="updateVehicleField('${v.id}', {one_time_deadline:'', one_time_target_soc:null})">✕ Annullér</button>
                  </div>
                ` : `
                  <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
                    <input type="datetime-local" id="ot-dt-${v.id}" class="dep-time-input" style="flex:1;min-width:165px" value="${(() => { const d = new Date(Date.now() + 86400000); d.setHours(8, 0, 0, 0); return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16); })()}" />
                    <select id="ot-soc-${v.id}" class="dep-time-input" style="width:82px">
                      <option value="80">80 %</option>
                      <option value="90">90 %</option>
                      <option value="100" selected>100 %</option>
                    </select>
                    <button type="button" class="dep-chip active" onclick="(function(){ const dt=document.getElementById('ot-dt-${v.id}')?.value; const soc=Number(document.getElementById('ot-soc-${v.id}')?.value||100); if(dt) updateVehicleField('${v.id}', {one_time_deadline: dt, one_time_target_soc: soc}); })()">Sæt tur</button>
                  </div>
                `}
              </div>
            </div>
          </div>
          ${v.charge_mode === "price_cap" ? `
            <div class="dep-card mt-sm">
              <div class="dep-head">
                <span class="dep-label">💸 Makspris (Prisloft)</span>
                <span class="dep-val" style="color:var(--tx-4ade80)">${Number(v.price_cap || 2.0).toFixed(2).replace(".", ",")} kr/kWh</span>
              </div>
              <input type="range" min="0.5" max="5.0" step="0.1" value="${v.price_cap || 2.0}" onchange="updateVehicleField('${v.id}', {price_cap: Number(this.value)})" />
            </div>
          ` : ""}
        ` : ""}
      </div>
    `;
  }).join("");
  if (!userIsEditing(grid, 'input[type="time"]')) grid.innerHTML = gridHtml;  // never redraw under a time being chosen

  renderHeroCockpit();
  renderCommuteAdvisor();
  renderTyresOverview();
  renderHistoryOverview();
  renderPriceChart();
}

let _commuteMap = null;
let _commuteMapKey = "";

let _heroArmedMode = null;
let _heroArmTimer = null;


// ---------------------------------------------------------------- Opsætningstjek (track D)
let setupChecks = { findings: [], hidden_count: 0 };
let _checksAt = 0;
const _checkUndo = {}; // finding id -> { token, until, text }

async function loadChecks(force) {
  if (!force && Date.now() - _checksAt < 30000) return;
  _checksAt = Date.now();
  try {
    setupChecks = await api("/api/checks");
  } catch (e) {
    setupChecks = { findings: [], hidden_count: 0 };
  }
  renderChecks();
}

function renderChecks() {
  const box = document.getElementById("setup-checks");
  if (!box) return;
  const undoIds = Object.keys(_checkUndo).filter((id) => _checkUndo[id].until > Date.now());
  const cards = [];
  for (const id of undoIds) {
    const u = _checkUndo[id];
    cards.push(`<div class="chk-card done" data-chk="${escapeHtml(id)}">
      <span class="chk-ico">✅</span><span class="chk-txt">${escapeHtml(u.text)} <span class="muted small">Du kan fortryde i ${Math.max(1, Math.ceil((u.until - Date.now()) / 1000))} sek.</span></span>
      <span class="chk-btns"><button type="button" class="btn small" onclick="undoCheck('${escapeHtml(id)}')">Fortryd</button></span></div>`);
  }
  for (const f of setupChecks.findings || []) {
    if (_checkUndo[f.id]) continue;
    const sig = escapeHtml(f.sig);
    cards.push(`<div class="chk-card ${f.severity === "error" ? "error" : ""}" data-chk="${escapeHtml(f.id)}">
      <span class="chk-ico">${f.severity === "error" ? "⛔" : "⚠️"}</span>
      <span class="chk-txt">${escapeHtml(f.text)}</span>
      <span class="chk-btns">
        ${f.fix ? `<button type="button" class="btn small primary" onclick="fixCheck('${escapeHtml(f.id)}', this)">${escapeHtml(f.fix.label || "Ret")}</button>` : (f.link ? `<button type="button" class="btn small" onclick="gotoTab('${f.link}')">Åbn</button>` : "")}
        <button type="button" class="btn small ghost" onclick="hideCheck('${escapeHtml(f.id)}','${sig}', this)">Skjul</button>
      </span></div>`);
  }
  if (setupChecks.hidden_count) {
    cards.push(`<div class="chk-hidden-note">${setupChecks.hidden_count} skjult · <button type="button" onclick="unhideChecks()">vis igen</button></div>`);
  }
  box.innerHTML = cards.join("");
  clearTimeout(window._chkTick);
  if (undoIds.length) window._chkTick = setTimeout(renderChecks, 1000);
}

window.gotoTab = (target) => {  // "settings" or "settings:beskeder" (tab:page)
  const [tab, sub] = String(target).split(":");
  document.querySelector(`.tab[data-tab="${tab}"]`)?.click();
  if (sub) document.querySelector(`#settings-subnav .subtab[data-sub="${sub}"]`)?.click();
};

function _leave(btn, after) {
  const card = btn?.closest(".chk-card");
  if (!card) return after();
  card.classList.add("leaving");
  setTimeout(after, 260);
}

window.fixCheck = async (id, btn) => {
  if (btn) { btn.disabled = true; btn.textContent = "Retter…"; }
  try {
    const r = await api(`/api/checks/${encodeURIComponent(id)}/fix`, { method: "POST", body: "{}" });
    if (!r.ok) {
      alert(r.error || "Det lykkedes ikke.");
    } else if (r.undo_token) {
      _checkUndo[id] = { token: r.undo_token, until: Date.now() + (r.undo_seconds || 120) * 1000, text: r.text || "Rettet." };
    }
  } catch (e) {
    alert(e.message || "Det lykkedes ikke.");
  }
  await loadChecks(true);
  await refreshAll();
};

window.undoCheck = async (id) => {
  const u = _checkUndo[id];
  if (!u) return;
  delete _checkUndo[id];
  try {
    const r = await api("/api/checks/undo", { method: "POST", body: JSON.stringify({ token: u.token }) });
    if (!r.ok) alert(r.error || "Det kunne ikke fortrydes.");
  } catch (e) {
    alert(e.message);
  }
  await loadChecks(true);
  await refreshAll();
};

window.hideCheck = (id, sig, btn) => {
  _leave(btn, async () => {
    await api(`/api/checks/${encodeURIComponent(id)}/hide`, { method: "POST", body: JSON.stringify({ sig }) }).catch(() => null);
    await loadChecks(true);
  });
};

window.unhideChecks = async () => {
  await api("/api/checks/unhide", { method: "POST", body: "{}" }).catch(() => null);
  await loadChecks(true);
};

// ---------------------------------------------------------------- Test opsætning
async function runSelfTest(resultId, btnId) {
  const out = document.getElementById(resultId);
  const btn = document.getElementById(btnId);
  if (!out || !btn) return;
  btn.disabled = true;
  const label = btn.textContent;
  btn.textContent = "Tester…";
  out.innerHTML = `<div class="muted small">Tjekker lader, bil, priser, husmåler og sikring – det tager cirka 10 sekunder…</div>`;
  try {
    const r = await api("/api/selftest", { method: "POST", body: "{}" });
    const ic = { ok: "✓", warning: "!", error: "×" };
    out.innerHTML = `<div class="st-sum ${r.status}">${escapeHtml(r.summary)}</div>` + r.lines.map((l, i) =>
      `<div class="st-row ${l.status}" style="animation-delay:${i * 30}ms"><span class="st-ic">${ic[l.status] || "?"}</span><span><strong>${escapeHtml(l.area)} · ${escapeHtml(l.name)}</strong><br>${escapeHtml(l.text)}</span></div>`).join("");
  } catch (e) {
    out.innerHTML = `<div class="st-sum error">${escapeHtml(e.message || "Testen kunne ikke køres.")}</div>`;
  }
  btn.disabled = false;
  btn.textContent = label;
}

// ---------------------------------------------------------------- Standardtilstand (stjerne)
function modeStar(v, mode) {
  const on = (v.default_charge_mode || "") === mode;
  return `<span class="mode-star ${on ? "on" : ""}" role="button" tabindex="0" title="${on ? "Standardtilstand for bilen" : "Gør til standardtilstand"}" aria-label="${on ? "Standardtilstand" : "Gør til standardtilstand"}" onclick="event.stopPropagation(); setDefaultMode('${v.id}','${mode}')">${on ? "★" : "☆"}</span>`;
}

window.setDefaultMode = async (vid, mode) => {
  const cur = state?.vehicles?.[vid]?.default_charge_mode || "";
  try {
    await api(`/api/vehicles/${vid}`, { method: "PATCH", body: JSON.stringify({ default_charge_mode: cur === mode ? "" : mode }) });
  } catch (e) {
    alert(e.message || "Kunne ikke gemme standardtilstanden.");
  }
  await refreshAll();
};

// ---------------------------------------------------------------- Plan: "klar kl." tekst
function renderPlanReady() {
  const box = document.getElementById("plan-ready-box");
  if (!box) return;
  const vs = Object.values(state?.vehicles || {}).filter((v) => v.ready_text);
  box.innerHTML = vs.map((v) => {
    const short = v.reaches_target === false;
    const lack = v.shortfall_pct != null && Number(v.shortfall_pct) > 0 ? ` – mangler ca. ${Math.round(Number(v.shortfall_pct))} %` : "";
    return `<div class="plan-ready ${short ? "short" : ""}">
      <span style="font-size:1.4rem">${short ? "⚠️" : "🔋"}</span>
      <div><div class="pr-car">${escapeHtml(v.name || "Bilen")}</div>
      <div class="pr-main">${escapeHtml(v.ready_text)}</div>
      ${short ? `<div class="pr-note">Bilen når ikke målet${lack}.</div>` : ""}</div></div>`;
  }).join("") + renderCheapFill();
}

// ---------------------------------------------------------------- "Fyld op når det er billigt" (kun et forslag)
// Beskeden åbner appen med ?cheap_fill=<bil>: vis Overblik med kortet (iPhone viser ingen knapper i beskeden).
let _cheapFillFocus = new URLSearchParams(location.search).get("cheap_fill");
function focusCheapFillFromUrl() {
  if (!_cheapFillFocus) return;
  const vid = _cheapFillFocus;
  _cheapFillFocus = null;
  const params = new URLSearchParams(location.search);
  params.delete("cheap_fill");
  const rest = params.toString();
  history.replaceState(null, "", `${location.pathname}${rest ? "?" + rest : ""}${location.hash}`);
  const tab = document.querySelector('#nav-tabs .tab[data-tab="dashboard"]');
  if (tab && !tab.classList.contains("active")) tab.click();
  const card = document.getElementById(`cheap-fill-${vid}`) || document.querySelector(".plan-ready.cheap-fill");
  if (!card) return;
  card.classList.add("cheap-fill-focus");
  setTimeout(() => card.scrollIntoView({ behavior: "smooth", block: "center" }), 50);
  setTimeout(() => card.classList.remove("cheap-fill-focus"), 4000);
}

function renderCheapFill() {
  const vs = Object.values(state?.vehicles || {});
  return vs.map((v) => {
    const cf = v.cheap_fill;
    const pend = v.cheap_fill_pending;
    if (pend && (!cf || cf.accepted)) {
      return `<div class="plan-ready cheap-fill" id="cheap-fill-${escapeHtml(v.id)}">
        <span style="font-size:1.4rem">🐷</span>
        <div><div class="pr-car">${escapeHtml(v.name || "Bilen")}</div>
        <div class="pr-main">Billig opfyldning valgt: ${Math.round(Number(pend.target_soc))} % ${pend.applied ? "i nat" : "– sæt bilen til inden natten"}</div>
        <div class="pr-note">Kun denne gang. Bagefter gælder det normale mål igen.</div></div></div>`;
    }
    if (!cf || cf.accepted) return "";
    return `<div class="plan-ready cheap-fill" id="cheap-fill-${escapeHtml(v.id)}">
      <span style="font-size:1.4rem">🐷</span>
      <div style="flex:1"><div class="pr-car">${escapeHtml(v.name || "Bilen")} · billig strøm</div>
      <div class="pr-main">${escapeHtml(cf.text)}</div>
      ${cf.estimated ? `<div class="pr-note">Priserne for de senere dage er skønnet.</div>` : ""}
      <div style="display:flex;gap:8px;margin-top:8px">
        <button type="button" class="btn small primary" onclick="answerCheapFill('${v.id}', '${cf.night}', true)">Ja, lad op</button>
        <button type="button" class="btn small ghost" onclick="answerCheapFill('${v.id}', '${cf.night}', false)">Nej tak</button>
      </div></div></div>`;
  }).join("");
}

window.answerCheapFill = async (vid, night, yes) => {
  try {
    const r = await api(`/api/vehicles/${vid}/cheap-fill`, { method: "POST", body: JSON.stringify({ night, answer: yes ? "yes" : "no" }) });
    if (r && r.ok === false) alert(r.error || "Forslaget gælder ikke længere.");
  } catch (e) {
    alert(e.message || "Kunne ikke gemme svaret.");
  }
  await refreshAll();
};

function renderHeroCockpit() {
  const heroEl = document.getElementById("hero-cockpit");
  const modeBarEl = document.getElementById("hero-mode-bar");
  if (!heroEl) return;
  const v = Object.values(state?.vehicles || {})[0];
  const ch = Object.values(state?.chargers || {})[0];
  const site = state?.site || {};
  if (!v) return;

  const soc = Math.round(Number(v.soc ?? 0));
  const targetSoc = Math.round(Number(v.effective_target_soc ?? v.target_soc ?? 80));
  const rangeKm = v.range_km != null ? Math.round(Number(v.range_km)) : null;
  const odoKm = historySummary?.odometer_km ? Math.round(Number(historySummary.odometer_km)) : null;
  const chPowerW = Number(ch?.power_w || 0);
  const charging = chPowerW > 150 || !!v.charging;
  const plugged = !!v.plugged || charging || (ch?.state && !["disconnected", "offline"].includes(String(ch.state).toLowerCase()));
  const hasSolar = !!site.has_solar;
  const pvW = Math.round(Number(site.pv_w || 0));
  const gridW = Math.round(Number(site.grid_w || 0));
  const houseW = Math.round(Number(site.house_w || 0));
  const sunToCarW = Math.round(Number(site.sun_to_car_w || 0));
  const hasBattery = !!site.has_battery || site.battery_soc != null || (site.battery_w != null && Math.abs(Number(site.battery_w)) > 10);
  const battW = Math.round(Number(site.battery_w || 0));
  const battSoc = site.battery_soc != null ? Math.round(Number(site.battery_soc)) : null;
  const priceNow = state?.price_now != null ? `${Number(state.price_now).toFixed(2).replace(".", ",")} kr/kWh` : "–";
  const lastSync = v.last_api_sync ? new Date(v.last_api_sync).toLocaleTimeString("da-DK", { hour: "2-digit", minute: "2-digit" }) : "–";

  const cs = String(v.charge_status || "").toLowerCase();
  const isStarting = !charging && plugged && (
    v.charge_now || ["starting", "scheduled_charging", "charging_now", "emergency_min_soc", "cheap_price_override", "solar_charging", "deadline_guard"].includes(cs)
  );
  const tel = v.telemetry || {};
  const shiftState = String(tel.shift_state || v.shift_state || "").toUpperCase();
  const speedKmh = Number(tel.speed_kmh ?? tel.speed ?? v.speed_kmh ?? 0);
  const isDriving = ["D", "R", "N"].includes(shiftState) || speedKmh > 1;
  const awayPwrKw = Number(tel.charger_power_kw ?? (Number(tel.charger_power_w || 0) / 1000) ?? 0);
  const isAwayCharging = !charging && !plugged && (String(tel.charging_state || "").toLowerCase() === "charging" || awayPwrKw > 0.2);
  const isAway = tel.is_home === false || tel.at_home === false || v.is_home === false || v.at_home === false;

  const statusMap = {
    waiting_cheap: "Venter på billig strøm",
    not_plugged: "Ikke sat til",
    waiting_solar: "Venter på solstrøm",
    waiting_cheap_or_solar: "Venter på sol/billig strøm",
    paused: "Sat på pause",
    manual: "Manuel styring",
    target_reached: "Mål nået",
    fuse_overload_protection: "Afventer sikring",
  };
  const statusLabel = isDriving
    ? (speedKmh > 1 ? `Ude at køre · ${Math.round(speedKmh)} km/t` : (shiftState === "R" ? "Bakker" : "Ude at køre"))
    : (charging
      ? `Lader · ${(chPowerW / 1000).toFixed(1).replace(".", ",")} kW`
      : (isAwayCharging
        ? `Lader ude · ${awayPwrKw.toFixed(1).replace(".", ",")} kW`
        : (isStarting ? "Starter laderen…" : (plugged ? (statusMap[cs] || "Tilsluttet") : (isAway ? "Parkeret ude" : "Parkeret")))));
  const statusCls = isDriving ? "driving" : ((charging || isAwayCharging) ? "charging" : (isStarting ? "starting" : (plugged ? "plugged" : "idle")));

  // Auto-switch car photo: custom uploaded photo (with _charging.webp if present), otherwise built-in model SVG or neutral fallback
  const fallbackImg = v.default_image_url || "/static/cars/generic_sedan.svg";
  const baseImg = v.resolved_image_url || v.image_url || fallbackImg;
  const cleanBase = baseImg.split("?")[0];
  const rawCarImg = (charging || plugged) && cleanBase.endsWith(".webp")
    ? (cleanBase.endsWith("_charging.webp") ? baseImg : baseImg.replace(/\.webp(\?.*)?$/, "_charging.webp$1"))
    : baseImg;
  const carImg = rawCarImg.startsWith("/") && !rawCarImg.includes("?") ? `${rawCarImg}?v=20261207-2201` : rawCarImg;

  // Ring stroke calculation (r = 54, circumference = 339.3)
  const circ = 2 * Math.PI * 54;
  const dash = circ * (Math.max(0, Math.min(100, soc)) / 100);
  const ringCol = soc <= 20 ? "#f87171" : (soc <= 35 ? "#facc15" : (charging ? "#4ade80" : "#38bdf8"));

  // Multi-source energy flow: Car <- Wallbox <- [Solar / Grid Tower / Home Battery]
  const solActive = charging && hasSolar && (sunToCarW > 150 || pvW > 200);
  const battActive = charging && hasBattery && battW > 100;
  const gridActive = charging && (!solActive || chPowerW > (sunToCarW || pvW) + (battActive ? battW : 0) + 150);
  const cableCol = charging ? (solActive && !gridActive ? "#facc15" : (battActive && !gridActive && !solActive ? "#38bdf8" : "#4ade80")) : (plugged ? "#38bdf8" : "rgba(148,163,184,0.28)");
  const flowDur = charging ? (chPowerW > 8000 ? "1.05s" : (chPowerW > 3500 ? "1.45s" : "1.95s")) : "3.5s";

  const fmtW = (w) => Math.abs(w) >= 1000 ? `${(w / 1000).toFixed(1).replace(".", ",")} kW` : `${Math.round(w)} W`;

  // High-craft illustrated SVG icons (3D-shaded, multi-tone)
  const mkWallboxSvg = (col, active) => `
    <svg viewBox="0 0 36 44" width="32" height="38" fill="none" aria-hidden="true">
      <defs>
        <linearGradient id="wb-body" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stop-color="#334155"/><stop offset="50%" stop-color="#1e293b"/><stop offset="100%" stop-color="#0f172a"/>
        </linearGradient>
        <linearGradient id="wb-face" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="#1e293b"/><stop offset="100%" stop-color="#090f1d"/>
        </linearGradient>
      </defs>
      <rect x="4" y="2" width="28" height="40" rx="7" fill="url(#wb-body)" stroke="${active ? col : "rgba(148,163,184,.38)"}" stroke-width="1.4"/>
      <rect x="7" y="5" width="22" height="34" rx="5" fill="url(#wb-face)"/>
      <rect class="hc-wb-led ${active ? "pulse" : ""}" x="16.2" y="9" width="3.6" height="10" rx="1.8" fill="${col}"/>
      ${active ? `<rect x="14.5" y="7.5" width="7" height="13" rx="3.5" fill="${col}" opacity="0.22"/>` : ""}
      <circle cx="18" cy="28.5" r="5.2" fill="#0b1324" stroke="${active ? col : "rgba(148,163,184,.45)"}" stroke-width="1.3"/>
      <circle cx="16.2" cy="27.3" r="0.9" fill="${col}"/><circle cx="19.8" cy="27.3" r="0.9" fill="${col}"/>
      <circle cx="18" cy="30.2" r="0.9" fill="${col}"/>
    </svg>`;

  const mkGridTowerSvg = (active) => {
    const c = active ? "#4ade80" : "#94a3b8";
    const glow = active ? "#86efac" : "#64748b";
    return `
    <svg viewBox="0 0 38 42" width="32" height="36" fill="none" aria-hidden="true">
      ${active ? `<circle cx="19" cy="18" r="15" fill="rgba(74,222,128,.12)"/>` : ""}
      <path d="M19 3L13.5 38M19 3L24.5 38" stroke="${c}" stroke-width="1.9" stroke-linecap="round"/>
      <path d="M7 12H31M5 20H33M11.5 29H26.5M8 38H30" stroke="${c}" stroke-width="1.7" stroke-linecap="round"/>
      <path d="M15.5 12L23 20M22.5 12L15 20M14.5 20L24 29M23.5 20L14 29M13.5 29L24.5 38M24.5 29L13.5 38" stroke="${c}" stroke-width="1.15" opacity="0.78"/>
      <circle cx="7" cy="14" r="1.5" fill="${glow}"/><circle cx="31" cy="14" r="1.5" fill="${glow}"/>
      <circle cx="5" cy="22" r="1.5" fill="${glow}"/><circle cx="33" cy="22" r="1.5" fill="${glow}"/>
    </svg>`;
  };

  const mkSolarSvg = (active) => `
    <svg viewBox="0 0 40 38" width="34" height="32" fill="none" aria-hidden="true">
      <defs>
        <linearGradient id="sol-glass" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stop-color="${active ? "#0284c7" : "#334155"}"/><stop offset="100%" stop-color="${active ? "#0c4a6e" : "#1e293b"}"/>
        </linearGradient>
      </defs>
      <circle cx="30" cy="9" r="5" fill="${active ? "#facc15" : "#64748b"}" opacity="${active ? "0.95" : "0.5"}"/>
      ${active ? `<circle cx="30" cy="9" r="8.5" fill="#facc15" opacity="0.22"/>` : ""}
      <path d="M4 31L9.5 16.5H29.5L35 31H4Z" fill="url(#sol-glass)" stroke="${active ? "#fde047" : "#94a3b8"}" stroke-width="1.4" stroke-linejoin="round"/>
      <path d="M14.5 16.5L11.5 31M19.5 16.5V31M24.5 16.5L27.5 31M6.8 23.8H32.2" stroke="${active ? "rgba(254,240,138,.55)" : "rgba(148,163,184,.4)"}" stroke-width="1.1"/>
      <path d="M19.5 31V35.5M14.5 35.5H24.5" stroke="#94a3b8" stroke-width="1.6" stroke-linecap="round"/>
    </svg>`;

  const mkBatterySvg = (socVal, active) => {
    const pct = Math.max(8, Math.min(100, socVal ?? 65));
    const barH = (pct / 100) * 20;
    const barY = 30 - barH;
    const c = active ? "#38bdf8" : "#94a3b8";
    return `
    <svg viewBox="0 0 34 40" width="28" height="34" fill="none" aria-hidden="true">
      <defs>
        <linearGradient id="bat-ch" x1="0" y1="0" x2="1" y2="1">
          <stop offset="0%" stop-color="#334155"/><stop offset="100%" stop-color="#0f172a"/>
        </linearGradient>
      </defs>
      <rect x="11" y="2" width="12" height="3.2" rx="1.4" fill="${c}"/>
      <rect x="5" y="5.5" width="24" height="31" rx="5" fill="url(#bat-ch)" stroke="${c}" stroke-width="1.4"/>
      <rect x="9.5" y="10" width="15" height="20" rx="2.5" fill="rgba(var(--rgb-15-23-42), .85)"/>
      <rect x="9.5" y="${barY.toFixed(1)}" width="15" height="${barH.toFixed(1)}" rx="2.2" fill="${active ? "#38bdf8" : "rgba(56,189,248,.45)"}"/>
      ${active ? `<rect x="9.5" y="${barY.toFixed(1)}" width="15" height="${barH.toFixed(1)}" rx="2.2" fill="#bae6fd" opacity="0.25"/>` : ""}
    </svg>`;
  };

  const hcSources = [];
  if (hasSolar) hcSources.push({ key: "solar", label: "Solceller", sub: fmtW(pvW), active: solActive, col: "#facc15", glow: "#fef08a", ico: mkSolarSvg(solActive) });
  hcSources.push({ key: "grid", label: "Elnet", sub: fmtW(gridW), active: gridActive, col: "#4ade80", glow: "#86efac", ico: mkGridTowerSvg(gridActive) });
  if (hasBattery) hcSources.push({ key: "battery", label: "Batteri", sub: [battSoc != null ? `${battSoc}%` : "", fmtW(battW)].filter(Boolean).join(" · "), active: battActive, col: "#38bdf8", glow: "#bae6fd", ico: mkBatterySvg(battSoc, battActive) });

  const wbIco = mkWallboxSvg(cableCol, charging);
  const wbSub = charging ? `${fmtW(chPowerW)}${ch?.current_a >= 1 ? ` · ${Math.round(ch.current_a)} A` : ""}` : (plugged ? "Tilsluttet" : "Klar");
  const carCablePath = "M812.6 391.6 L791.7 406.1 L775.3 429.6 L766.3 452.4 L759.3 475.4 L753.5 498.3 L748.0 521.1 L742.9 544.0 L738.3 566.6 L733.2 589.9 L728.2 612.4 L722.7 635.4 L715.5 658.3 L705.5 681.8 L691.9 698.4 L668.7 716.0 L645.4 726.1 L622.2 733.6 L599.0 739.4 L575.8 743.8 L552.6 746.7 L529.3 747.4 L506.1 745.1 L482.9 739.5 L459.7 729.0 L436.5 711.9 L420.8 695.9 L405.8 673.5 L395.0 651.0 L387.1 628.0 L381.7 605.1 L378.1 582.2 L376.2 559.2 L374.9 535.9 L374.5 513.5 L373.8 496.0";
  // Stage coordinates (viewBox 440 x 116): car image (310px wide, centered in 440px -> left=65px)
  // Pedestal base in car image is at 374/1376 = 27.18% -> x = 65 + 310*0.2718 = 149
  const dropX = 149;
  const wbX = 128;
  const wbY = 64;
  const srcX = 352;
  const srcYs = hcSources.length === 1 ? [64] : (hcSources.length === 2 ? [30, 92] : [22, 60, 98]);
  const carToWbPath = `M ${wbX},${wbY - 26} C ${wbX},22 ${dropX},26 ${dropX},0`;

  heroEl.className = `card hero-cockpit ${statusCls}`;
  heroEl.innerHTML = `
    ${state.dry_run ? `<div style="margin-bottom:10px;padding:10px 14px;border-radius:12px;background:rgba(239,68,68,.18);border:1px solid rgba(248,113,113,.55);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;font-size:13px;color:var(--tx-fecaca)"><span>⚠️ <strong>ADVARSEL: Prøvekørsel er AKTIV — BILEN BLIVER IKKE LADET!</strong> EV Ledger simulerer kun og sender ingen kommandoer til ladeboksen.${ch?.shadow_action ? ` (${escapeHtml(ch.shadow_action)})` : ""}</span><button type="button" class="btn danger small" onclick="toggleDryRun(false)">Slå Dry-Run fra nu</button></div>` : ""}
    <div class="hc-grid">
      <div class="hc-info-col">
        <div class="hc-title-row">
          <h2 class="hc-name">${escapeHtml(v.name)}</h2>
          <span class="hc-pill ${statusCls}"><i class="hc-dot"></i>${statusLabel}</span>
        </div>
        <div class="hc-model-sub">${escapeHtml(modelLabel(v))} · ${fmtNum(v.capacity_kwh, 1)} kWh</div>
        ${v.last_api_sync ? `<div class="hc-updated">Sidst opdateret kl. ${lastSync}</div>` : ""}
      </div>

      <div class="hc-facts">
        <div class="hc-fact"><span>Kilometerstand</span><strong>${odoKm != null ? `${odoKm.toLocaleString("da-DK")} km` : "–"}</strong></div>
        ${(plugged || charging || isAwayCharging) ? `<div class="hc-fact"><span>Ladeeffekt</span><strong>${charging ? `${(chPowerW / 1000).toFixed(1).replace(".", ",")} kW` : (isAwayCharging ? `${awayPwrKw.toFixed(1).replace(".", ",")} kW` : "0,0 kW")}</strong></div>` : ""}
        ${(plugged || charging) ? `<div class="hc-fact"><span>Klar senest</span><strong>${readyTime(v, "07:00", true)}</strong></div>` : ""}
        <div class="hc-fact"><span>Elpris nu</span><strong>${priceNow}</strong></div>
      </div>

      <div class="hc-car-stage">
        <div class="hc-car-wrap">
          <img src="${escapeHtml(carImg)}" data-fb="${escapeHtml(fallbackImg)}" onerror="this.onerror=null;this.src=this.dataset.fb" alt="${escapeHtml(v.name || "")}" class="hc-car-img ${charging ? "is-charging" : ""}" />
          ${(charging || plugged) && rawCarImg.includes("_charging.webp") ? `
            <svg class="hc-car-cable-overlay ${charging ? "" : "wait"}" viewBox="0 0 1376 768" aria-hidden="true">
              <path class="hc-cable-base" pathLength="1" d="${carCablePath}"/>
              <path class="hc-cable-glow" d="${carCablePath}"/>
              <path class="hc-cable-flow" pathLength="1" d="${carCablePath}"/>
              <circle class="hc-cable-port" cx="812.6" cy="391.6" r="10"/>
            </svg>
          ` : ""}
        </div>
      </div>

      <div class="hc-ring-wrap">
        <div class="hc-ring-col">
          <svg class="hc-ring-svg" viewBox="0 0 130 130">
            <circle cx="65" cy="65" r="54" fill="none" stroke="rgba(148,163,184,0.12)" stroke-width="5.5" />
            <circle cx="65" cy="65" r="54" fill="none" stroke="${ringCol}" stroke-width="5.5" stroke-linecap="round"
              stroke-dasharray="${dash.toFixed(1)} ${circ.toFixed(1)}" transform="rotate(-90 65 65)" />
          </svg>
          <div class="hc-ring-text">
            <div class="hc-soc">${soc}<span>%</span></div>
            <div class="muted small">${rangeKm != null ? `${rangeKm} km` : ""}</div>
            ${(plugged || charging) ? `<div class="hc-target">Mål ${targetSoc} %</div>` : ""}
          </div>
        </div>
        ${(charging || plugged) ? `
          <div class="hc-flow-stage">
            <div class="hc-dock">
              <div class="hc-src-node wallbox ${charging ? (solActive && !gridActive ? "solar active" : "active") : ""}">
                <span class="hc-src-ico">${wbIco}</span>
                <div class="hc-node-txt"><strong>${charging ? "Ladestander" : "Ladeboks"}</strong><small>${wbSub}</small></div>
              </div>
              ${hcSources.map((s) => `
                <div class="hc-dock-wire ${s.active ? "on" : ""}" style="--wc:${s.col};--wspd:${flowDur}"></div>
                <div class="hc-src-node ${s.key} ${s.active ? "active" : ""}">
                  <span class="hc-src-ico">${s.ico}</span>
                  <div class="hc-node-txt"><strong>${s.label}</strong><small>${s.sub}</small></div>
                </div>
              `).join("")}
            </div>
          </div>
        ` : ""}
      </div>
    </div>
    ${v.supports_commands ? (() => {
      const tel = v.telemetry || {};
      const locked = tel.locked === true;
      const clim = tel.climate_on === true;
      const defr = tel.defrost_on === true;
      const sent = tel.sentry_mode === true;
      const carLim = tel.charge_limit_soc != null ? Math.round(Number(tel.charge_limit_soc)) : null;
      const nextLim = carLim != null && carLim >= 95 ? 80 : 100;
      const cmds = [
        {
          id: "lock", cmd: locked ? "door_unlock" : "door_lock", active: !locked, tone: "blue",
          label: locked ? "Låst" : "Ulåst", confirm: locked ? "Lås op?" : "Lås bil?",
          ico: locked
            ? `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="10" rx="2.5"/><path d="M8 11V7.5a4 4 0 0 1 8 0V11"/></svg>`
            : `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="11" width="14" height="10" rx="2.5"/><path d="M8 11V7.5a4 4 0 0 1 7.6-1.6"/></svg>`,
        },
        {
          id: "climate", cmd: clim ? "climate_off" : "climate_on", active: clim, tone: "blue",
          label: clim ? "Klima tændt" : "Klima", confirm: clim ? "Sluk klima?" : "Tænd klima?",
          ico: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 12c0-3 2.5-5 5-5 1.5 0 2.5 1 2.5 2.5S18 12 15 12h-3zm0 0c0 3-2.5 5-5 5-1.5 0-2.5-1-2.5-2.5S6 12 9 12h3zm0 0c-3 0-5-2.5-5-5 0-1.5 1-2.5 2.5-2.5S12 6 12 9v3zm0 0c3 0 5 2.5 5 5 0 1.5-1 2.5-2.5 2.5S12 18 12 15v-3z"/></svg>`,
        },
        {
          id: "defrost", cmd: defr ? "defrost_off" : "defrost_on", active: defr, tone: "orange",
          label: defr ? "Afrim aktiv" : "Afrimning", confirm: defr ? "Stop afrim?" : "Start afrim?",
          ico: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M4 17l3-9h10l3 9H4z"/><path d="M9 13c0-1.5 1-2 1-3.5M12 13c0-1.5 1-2 1-3.5M15 13c0-1.5 1-2 1-3.5"/></svg>`,
        },
        {
          id: "sentry", cmd: sent ? "sentry_off" : "sentry_on", active: sent, tone: "red",
          label: sent ? "Sentry til" : "Sentry", confirm: sent ? "Slå Sentry fra?" : "Slå Sentry til?",
          ico: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l7 3v5c0 4.5-3 8.2-7 10-4-1.8-7-5.5-7-10V6l7-3z"/><circle cx="12" cy="11" r="2.2"/></svg>`,
        },
        {
          id: "lights", cmd: "flash_lights", active: false, tone: "blue",
          label: "Blink lys", confirm: "Blink lygter?",
          ico: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M13 6H9a6 6 0 0 0 0 12h4a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2z"/><path d="M18 8l3-1M18 12h3.5M18 16l3 1"/></svg>`,
        },
        {
          id: "port", cmd: "open_charge_port", active: false, tone: "blue",
          label: "Ladeport", confirm: "Åbn port?",
          ico: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2L4 14h7l-1 8 9-12h-7l1-8z"/></svg>`,
        },
        ...(plugged || charging ? [{
          id: "limit", cmd: "set_charge_limit", params: { percent: nextLim }, active: carLim != null && carLim >= 95, tone: "green",
          label: `${carLim != null ? `${carLim}%` : "–"}`, confirm: `Sæt til ${nextLim}%?`,
          ico: `<svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="7" width="16" height="10" rx="2.5"/><path d="M21 10.5v3"/><rect x="5.5" y="9.5" width="${carLim != null && carLim >= 95 ? "11" : "8"}" height="5" rx="1" fill="currentColor" stroke="none"/></svg>`,
        }] : []),
      ];
      return `
      <div class="hc-cmd-bar">
        ${cmds.map((c) => `
          <button type="button" class="hc-cmd-btn ${c.active ? `is-on tone-${c.tone}` : ""}"
            data-vid="${v.id}" data-cmd="${c.cmd}" data-params='${JSON.stringify(c.params || {})}'
            data-label="${escapeHtml(c.label)}" data-confirm="${escapeHtml(c.confirm)}"
            onclick="armVehCmd(this)">
            <span class="hc-cmd-ico">${c.ico}</span>
            <span class="hc-cmd-lbl">${escapeHtml(c.label)}</span>
            <span class="hc-cmd-prog"></span>
          </button>
        `).join("")}
      </div>`;
    })() : ""}
  `;

  const chargeFoldEl = document.getElementById("charge-fold");
  if (chargeFoldEl) chargeFoldEl.classList.toggle("hidden", !(plugged || charging));

  if (modeBarEl && !userIsEditing(modeBarEl, "input")) {  // never redraw under a time being chosen
    if (!(plugged || charging)) {
      _heroArmedMode = null;
      window._heroOtOpen = false;
      modeBarEl.classList.add("hidden");
      modeBarEl.innerHTML = "";
    } else {
      modeBarEl.classList.remove("hidden");
      const curMode = String(v.charge_mode || "smart").toLowerCase();
    const wpOn = Boolean(v.week_plan_enabled);
    const otAct = Boolean(v.one_time_active);
    const activeKey = otAct ? "onetime" : (curMode === "smart" && wpOn ? "schedule" : curMode);
    const modes = [
      { id: "smart", ico: "⚡", lbl: "Smart (billigst)", sub: "Automatisk elpris" },
      { id: "schedule", ico: "📅", lbl: "Ugeplan", sub: wpOn ? "Ugeplanen er aktiv" : "Brug ugeplanen" },
      { id: "onetime", ico: "🗺️", lbl: "Engangstur", sub: otAct ? `${Math.round(v.one_time_target_soc || 100)} % planlagt` : "Sæt enkelt tur" },
      ...(hasSolar ? [{ id: "pv_only", ico: "☀️", lbl: "Kun sol", sub: "100 % soloverskud" }] : []),
      { id: "now", ico: "🚀", lbl: "Lad nu", sub: "Fuld styrke straks" },
      { id: "pause", ico: "⏸️", lbl: "Pause", sub: "Sæt på hold" },
      { id: "off", ico: "⏹️", lbl: "Fra", sub: "Ingen opladning" },
    ];
    const defaultOt = (() => {
      const d = new Date(Date.now() + 86400000);
      d.setHours(8, 0, 0, 0);
      return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
    })();
    const otDrawerHtml = window._heroOtOpen ? `
      <div style="margin-top:10px;padding:12px 14px;border-radius:14px;background:rgba(var(--rgb-30-41-59), .82);border:1px solid rgba(167,139,250,.45);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
        <div>
          <strong style="font-size:13px;color:var(--tx-e9d5ff)">🗺️ Planlæg engangstur</strong>
          <div class="muted small">Overtrumfer midlertidigt ugeplanen og nulstilles automatisk efter afgang.</div>
        </div>
        ${otAct ? `
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <span class="small" style="color:var(--tx-e9d5ff)"><strong>${escapeHtml(v.active_schedule_label || v.one_time_deadline)}</strong></span>
            <button type="button" class="dep-chip" style="border-color:rgba(248,113,113,.5);color:var(--tx-fca5a5)" id="hc-ot-cancel">✕ Annullér engangstur</button>
            <button type="button" class="dep-chip" id="hc-ot-close">Luk</button>
          </div>
        ` : `
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
            <input type="datetime-local" id="hc-ot-dt" class="dep-time-input" style="max-width:200px" value="${defaultOt}" />
            <select id="hc-ot-soc" class="dep-time-input" style="width:84px">
              <option value="80">80 %</option>
              <option value="90">90 %</option>
              <option value="100" selected>100 %</option>
            </select>
            <button type="button" class="dep-chip active" id="hc-ot-save">🚀 Bekræft engangstur</button>
            <button type="button" class="dep-chip" id="hc-ot-close">Luk</button>
          </div>
        `}
      </div>
    ` : "";

    modeBarEl.innerHTML = `<div class="hc-mode-bar">${modes.map((m) => {
      const isAct = activeKey === m.id;
      const isArm = _heroArmedMode === m.id;
      const armTxt = m.id === "onetime" ? (otAct ? "Tryk igen for at rette/stoppe" : "Tryk igen for at vælge tid") : "Tryk igen for at aktivere";
      return `<button type="button" class="hc-mode-btn ${isAct ? "active" : ""} ${isArm ? "armed" : ""}" data-hmode="${m.id}">
        <span class="m-ico">${m.ico}</span>
        <span class="m-lbl">${m.lbl}${["schedule", "onetime"].includes(m.id) ? "" : modeStar(v, m.id)}</span>
        <span class="m-sub">${isArm ? armTxt : (isAct ? "Aktiv nu" : m.sub)}</span>
        ${isArm ? `<span class="m-prog"></span>` : ""}
      </button>`;
    }).join("")}</div>${otDrawerHtml}${activeKey === "smart" || activeKey === "onetime" ? smartDaysHtml(v) : ""}`;

    modeBarEl.querySelectorAll("[data-hmode]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const mode = btn.dataset.hmode;
        if (mode === activeKey && mode !== "onetime" && !_heroArmedMode) return;
        if (_heroArmedMode === mode) {
          clearTimeout(_heroArmTimer);
          _heroArmedMode = null;
          if (mode === "onetime") {
            window._heroOtOpen = true;
            renderHeroCockpit();
            return;
          }
          window._heroOtOpen = false;
          renderHeroCockpit();
          if (mode === "schedule") {
            await api(`/api/vehicles/${v.id}`, { method: "PATCH", body: JSON.stringify({ charge_mode: "smart", week_plan_enabled: true, one_time_deadline: "", one_time_target_soc: null }) });
          } else if (mode === "smart") {
            await api(`/api/vehicles/${v.id}`, { method: "PATCH", body: JSON.stringify({ charge_mode: "smart", week_plan_enabled: false, one_time_deadline: "", one_time_target_soc: null }) });
          } else {
            await api(`/api/vehicles/${v.id}`, { method: "PATCH", body: JSON.stringify({ charge_mode: mode }) });
          }
          await refreshAll();
          return;
        }
        clearTimeout(_heroArmTimer);
        _heroArmedMode = mode;
        renderHeroCockpit();
        _heroArmTimer = setTimeout(() => { _heroArmedMode = null; renderHeroCockpit(); }, 5000);
      });
    });

    document.getElementById("hc-ot-close")?.addEventListener("click", () => {
      window._heroOtOpen = false;
      renderHeroCockpit();
    });
    document.getElementById("hc-ot-save")?.addEventListener("click", async () => {
      const dt = document.getElementById("hc-ot-dt")?.value;
      const soc = Number(document.getElementById("hc-ot-soc")?.value || 100);
      if (!dt) return;
      window._heroOtOpen = false;
      await api(`/api/vehicles/${v.id}`, { method: "PATCH", body: JSON.stringify({ charge_mode: "smart", one_time_deadline: dt, one_time_target_soc: soc }) });
      await refreshAll();
    });
    document.getElementById("hc-ot-cancel")?.addEventListener("click", async () => {
      window._heroOtOpen = false;
      await api(`/api/vehicles/${v.id}`, { method: "PATCH", body: JSON.stringify({ one_time_deadline: "", one_time_target_soc: null }) });
      await refreshAll();
    });
    }
  }
}

function renderHistoryOverview() {
  const el = document.getElementById("history-overview-card");
  const sumEl = document.getElementById("history-fold-sum");
  const chSum = document.getElementById("charge-fold-sum");
  const v = Object.values(state?.vehicles || {})[0];
  if (chSum && v) {
    chSum.textContent = `· Mål ${Math.round(v.target_soc || 80)} % · Klar senest ${readyTime(v, "07:00", true)}`;
  }
  if (!el || !historySummary) return;
  const h = historySummary;
  const curMonth = new Date().toISOString().slice(0, 7);
  const mRow = (h.months || []).find((m) => m.month === curMonth);
  const mKm = mRow ? Math.round(mRow.distance_km || 0) : 0;
  const lc = h.last_charge || null;
  const lt = h.last_trip || null;
  const costKm = h.total_km > 10 ? (h.total_cost / h.total_km).toFixed(2).replace(".", ",") : "–";
  if (sumEl) {
    sumEl.textContent = `· ${mKm} km denne måned${lc ? ` · seneste opladning ${Number(lc.price || 0).toFixed(2).replace(".", ",")} kr.` : ""}`;
  }
  el.innerHTML = `
    <div class="cm-tier-grid">
      <div class="cm-tier-card">
        <div class="muted small" style="margin-bottom:6px"><strong>KØRSEL &amp; HISTORIK</strong></div>
        <div class="hc-fact"><span>Denne måned</span><strong>${mKm.toLocaleString("da-DK")} km</strong></div>
        <div class="hc-fact"><span>Total distance</span><strong>${Math.round(h.total_km || 0).toLocaleString("da-DK")} km</strong></div>
        <div class="hc-fact"><span>Antal ture</span><strong>${h.trips_count || 0}</strong></div>
        <div class="hc-fact"><span>Seneste tur</span><strong>${lt ? `${Number(lt.distance_km || 0).toFixed(1).replace(".", ",")} km` : "–"}</strong></div>
      </div>
      <div class="cm-tier-card">
        <div class="muted small" style="margin-bottom:6px"><strong>ØKONOMI</strong></div>
        <div class="hc-fact"><span>Pris pr. km</span><strong>${costKm} kr/km</strong></div>
        <div class="hc-fact"><span>Effektivitetsscore</span><strong style="color:var(--tx-4ade80)">${h.battery_efficiency_score || 100} %</strong></div>
        <div class="hc-fact"><span>Månedlig performance</span><strong style="color:var(--tx-4ade80)">↑ ${h.monthly_performance || 100} %</strong></div>
        <div class="hc-fact"><span>Antal opladninger</span><strong>${h.sessions_count || 0}</strong></div>
      </div>
      <div class="cm-tier-card">
        <div class="muted small" style="margin-bottom:6px"><strong>SENESTE OPLADNING</strong></div>
        <div class="hc-fact"><span>Opladet energi</span><strong>${lc ? `${Number(lc.kwh || 0).toFixed(2).replace(".", ",")} kWh` : "–"}</strong></div>
        <div class="hc-fact"><span>Total pris</span><strong>${lc ? `${Number(lc.price || 0).toFixed(2).replace(".", ",")} kr.` : "–"}</strong></div>
        <div class="hc-fact"><span>Batteri</span><strong>${lc && lc.start_battery_pct != null && lc.end_battery_pct != null ? `${Math.round(lc.start_battery_pct)} → ${Math.round(lc.end_battery_pct)} %` : "–"}</strong></div>
        <div class="hc-fact"><span>I år (${new Date().getFullYear()})</span><strong>${h.cost_chart ? `${Math.round(h.cost_chart.kwh || 0).toLocaleString("da-DK")} kWh` : "–"}</strong></div>
      </div>
    </div>
  `;
}

function renderCommuteAdvisor() {
  const el = document.getElementById("commute-advisor-card");
  if (!el) return;
  const v = Object.values(state?.vehicles || {})[0];
  const adv = v?.commute_advice;
  const stripEl = document.getElementById("commute-timeline-strip");
  const foldSum = document.getElementById("commute-fold-sum");
  if (!adv || !adv.enabled) {
    _commuteMap = null;
    _commuteMapKey = "";
    if (stripEl) stripEl.innerHTML = "";
    if (foldSum) foldSum.textContent = "· Opsæt daglig rute";
    el.innerHTML = `
      <div class="card-head">
        <div>
          <h2>🧭 Pendler- &amp; Lade-rådgiver</h2>
          <p class="muted small">Indtast den adresse du kører til i hverdagen — så viser EV Ledger køreturen på kort, sammenligner forventet vs. faktisk forbrug og regner ud, hvornår strømmen er billigst.</p>
        </div>
        <button type="button" class="btn primary small" onclick="openWeekScheduleTab()">Opsæt pendling</button>
      </div>
    `;
    return;
  }
  const cls = adv.action === "wait" ? "charging" : (adv.action === "charge_now" ? "warn" : "solar");
  const safeOpt = adv.safe_option || null;
  const cheapOpt = adv.cheapest_option || null;
  const optionsHtml = (safeOpt && cheapOpt) ? `
    <div class="cm-tier-grid" id="cm-adv-tiers">
      <div class="cm-tier-card safe">
        <div class="cm-tier-top">
          <span class="cm-tier-badge safe">🛡️ Tryg ladning (≥ ${safeOpt.comfort_soc} % buffer)</span>
          <strong>${safeOpt.price != null ? `${safeOpt.price.toFixed(2).replace(".", ",")} kr/kWh` : "Pris ej ude"}</strong>
        </div>
        <div class="cm-tier-main">${safeOpt.day_name}${safeOpt.hour ? ` kl. ${safeOpt.hour}` : ""}${safeOpt.est_cost_dkk != null ? ` · <span style="color:var(--tx-7dd3fc)">≈ ${Math.round(safeOpt.est_cost_dkk)} kr</span>` : ""}</div>
        <div class="muted" style="font-size:11px">
          Batteri efter dagens tur: ca. <strong>${Math.round(safeOpt.soc_after)} %</strong>${safeOpt.charge_kwh ? ` (mangler ~${String(safeOpt.charge_kwh).replace(".", ",")} kWh op til ${safeOpt.target_soc || 100} %)` : ""}
          ${safeOpt.same_as_cheapest
            ? " · Samme dag som absolut billigst!"
            : (safeOpt.extra_cost_vs_cheapest_dkk >= 1
                ? ` · Kun ca. ${Math.round(safeOpt.extra_cost_vs_cheapest_dkk)} kr dyrere end absolut billigst`
                : " · Næsten samme pris som billigst")}
        </div>
      </div>
      <div class="cm-tier-card cheapest">
        <div class="cm-tier-top">
          <span class="cm-tier-badge cheapest">⭐ Absolut billigst (≥ ${cheapOpt.min_soc} % reserve)</span>
          <strong>${cheapOpt.price != null ? `${cheapOpt.price.toFixed(2).replace(".", ",")} kr/kWh` : "Pris ej ude"}</strong>
        </div>
        <div class="cm-tier-main">${cheapOpt.day_name}${cheapOpt.hour ? ` kl. ${cheapOpt.hour}` : ""}${cheapOpt.est_cost_dkk != null ? ` · <span style="color:var(--tx-86efac)">≈ ${Math.round(cheapOpt.est_cost_dkk)} kr</span>` : ""}</div>
        <div class="muted" style="font-size:11px">
          Batteri efter dagens tur: ca. <strong>${Math.round(cheapOpt.soc_after)} %</strong>${cheapOpt.charge_kwh ? ` (mangler ~${String(cheapOpt.charge_kwh).replace(".", ",")} kWh op til ${cheapOpt.target_soc || 100} %)` : ""}
          ${cheapOpt.savings_vs_today_dkk >= 2 ? ` · Sparer ca. <strong>${Math.round(cheapOpt.savings_vs_today_dkk)} kr</strong> ift. i dag` : " · Laveste pris i dit vindue"}
        </div>
      </div>
    </div>
  ` : "";

  const bridgeOpt = adv.bridge_option || null;
  const stretchAdv = adv.stretch_advice || null;
  const smartTipsHtml = (bridgeOpt || stretchAdv) ? `
    <div style="display:grid;gap:8px;margin-top:8px">
      ${bridgeOpt ? `
        <div style="padding:10px 12px;border-radius:12px;background:rgba(245,158,11,.13);border:1px solid rgba(251,191,36,.42);display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;font-size:12px;color:var(--tx-fde68a)">
          <span>${escapeHtml(bridgeOpt.text)}</span>
          <button type="button" class="dep-chip active" onclick="updateVehicleField('${v.id}', {target_soc:${bridgeOpt.bridge_target_soc}})">🔋 Sæt midlertidigt mål til ${bridgeOpt.bridge_target_soc} %</button>
        </div>
      ` : ""}
      ${stretchAdv ? `
        <div style="padding:10px 12px;border-radius:12px;background:${stretchAdv.recommended ? "rgba(34,197,94,.12)" : "rgba(56,189,248,.1)"};border:1px solid ${stretchAdv.recommended ? "rgba(74,222,128,.35)" : "rgba(148,163,184,.25)"};display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;font-size:12px;color:${stretchAdv.recommended ? "#bbf7d0" : "#cbd5e1"}">
          <span>${escapeHtml(stretchAdv.text)}</span>
          ${stretchAdv.recommended && Math.round(v.target_soc || 80) !== stretchAdv.suggested_soc ? `<button type="button" class="dep-chip active" onclick="updateVehicleField('${v.id}', {target_soc:${stretchAdv.suggested_soc}})">🔋 Sæt til ${stretchAdv.suggested_soc} %</button>` : ""}
        </div>
      ` : ""}
    </div>
  ` : "";

  const daysHtml = (adv.days || []).map((d) => {
    const isBest = cheapOpt && d.date === cheapOpt.date && d.best_price != null;
    const isSafe = safeOpt && d.date === safeOpt.date && d.best_price != null;
    const socCol = d.below_reserve ? "#f87171" : (d.below_comfort ? "#facc15" : "#4ade80");
    const w = d.weather;
    const weatherLine = w
      ? `<div class="cm-day-weather" title="${w.label} · Morgen ${w.temp_morning}°C / Eftermiddag ${w.temp_afternoon}°C · Vind ${w.wind_ms} m/s · Nedbør ${w.precip_mm} mm">${w.icon} ${Math.round(w.temp_morning)}°/${Math.round(w.temp_max)}° · ${Math.round(w.wind_ms)}m/s</div>`
      : "";
    const preheatPill = d.is_commute && d.preheat_kwh > 0
      ? `<div class="cm-day-preheat">🔥 +${String(d.preheat_kwh).replace(".", ",")} kWh varme</div>`
      : "";
    const badgeHtml = isBest && isSafe
      ? `<span class="cm-day-badge">⭐ Tryg &amp; billigst</span>`
      : `${isBest ? `<span class="cm-day-badge">⭐ Billigst</span>` : ""}${isSafe ? `<span class="cm-day-badge safe">🛡️ Tryg</span>` : ""}`;
    return `
      <div class="cm-day-card ${isBest ? "best" : ""} ${isSafe && !isBest ? "safe-pick" : ""} ${d.below_reserve ? "low" : ""}">
        <div class="cm-day-name">${d.day_name}</div>
        ${weatherLine}
        <div class="cm-day-soc" style="color:${socCol}">${adv.planned_charge_applied ? "≈ " : ""}${Math.round(d.soc_end)} %</div>
        <div class="muted" style="font-size:10.5px">${d.is_commute ? `−${d.km} km · ${String(d.kwh_day).replace(".", ",")} kWh` : "Ingen pendling"}</div>
        ${preheatPill}
        <div class="cm-day-price">${d.best_price != null ? `${d.best_price.toFixed(2).replace(".", ",")} kr · ${d.best_hour}` : "Pris ej ude"}</div>
        ${d.est_charge_cost_dkk != null ? `<div style="font-size:11px;font-weight:700;color:var(--tx-e2e8f0);margin-top:2px">≈ ${Math.round(d.est_charge_cost_dkk)} kr <span class="muted" style="font-weight:400">(${String(d.charge_kwh).replace(".", ",")} kWh)</span></div>` : ""}
        ${badgeHtml}
        ${d.below_reserve ? `<span class="cm-day-badge" style="background:rgba(239,68,68,0.25);color:var(--tx-fca5a5)">Lad før</span>` : ""}
      </div>
    `;
  }).join("");

  const actualRows = (adv.recent_actual_days || []).map((r) => `
    <div class="cm-actual-row">
      <span><strong>${r.date.slice(5)}</strong> · ${r.km} km (${r.trips}t)</span>
      <span>${r.kwh > 0 ? `<strong style="color:var(--tx-4ade80)">${r.kwh.toFixed(1).replace(".", ",")} kWh</strong>` : "–"}${r.wh_per_km ? ` · ${r.wh_per_km} Wh/km` : ""}${r.avg_temp_c != null ? ` · ${r.avg_temp_c}°C` : ""}</span>
    </div>
  `).join("") || `<div class="muted small">Ingen nylige køreture fundet endnu.</div>`;

  const hasCoords = Array.isArray(adv.route_coords) && adv.route_coords.length >= 2;
  const mapKey = hasCoords ? `${adv.home_lat},${adv.home_lon}|${adv.dest_lat},${adv.dest_lon}|${adv.route_coords.length}` : "";

  if (stripEl) {
    const firstCh = Object.values(state?.chargers || {})[0];
    const isPlugged = Boolean(
      v.plugged || v.charging || Number(firstCh?.power_w || 0) > 150
      || (firstCh?.state && !["disconnected", "offline"].includes(String(firstCh.state).toLowerCase()))
    );
    const stratNow = v.plan_strategy || "daily";
    const todayKey = new Date().toISOString().slice(0, 10);
    const dismissed = localStorage.getItem("evl_skip_prompt_dismissed") === todayKey;
    const showAskSkip = isPlugged && adv.action === "wait" && stratNow === "daily" && !dismissed && cheapOpt?.day_name;
    const askSkipHtml = showAskSkip ? `
      <div style="padding:10px 12px;border-radius:11px;background:rgba(var(--rgb-15-23-42), .65);border:1px solid rgba(56,189,248,.45);display:grid;gap:7px">
        <div style="font-size:12.5px;color:var(--tx-f8fafc)"><strong>💬 Vil du springe i nat over og vente til ${escapeHtml(cheapOpt.day_name.toLowerCase())} kl. ${escapeHtml(cheapOpt.hour || "")}?</strong></div>
        <div class="muted small">Standardplanen gør bilen klar i morgen kl. <strong>${escapeHtml(readyTimeTomorrow(v, "06:15"))}</strong> i de billigste timer. Venter du til ${escapeHtml(cheapOpt.day_name.toLowerCase())} (${cheapOpt.price != null ? cheapOpt.price.toFixed(2).replace(".", ",") : "?"} kr/kWh), sparer du ca. <strong>${Math.round(cheapOpt.savings_vs_today_dkk || adv.savings_dkk || 0)} kr</strong>.</div>
        <div style="display:flex;gap:7px;flex-wrap:wrap">
          <button type="button" class="dep-chip active" onclick="updateVehicleField('${v.id}', {plan_strategy:'week_cheapest'})">✅ Ja, vent til ${escapeHtml(cheapOpt.day_name.toLowerCase())}</button>
          <button type="button" class="dep-chip" onclick="localStorage.setItem('evl_skip_prompt_dismissed','${todayKey}'); renderCommuteAdvisor();">⚡ Nej, gør klar til i morgen kl. ${escapeHtml(readyTimeTomorrow(v, "06:15"))}</button>
        </div>
      </div>
    ` : "";
    const assistantActions = isPlugged ? [
      (Math.round(v.session_target_soc || 0) !== 100 && Math.round(v.target_soc || 80) < 100) ? `<button type="button" class="dep-chip active" onclick="updateVehicleField('${v.id}', {session_target_soc:100, plan_strategy:'daily'})">💯 Lad til 100 % denne gang (billigst til kl. ${escapeHtml(readyTime(v, "06:15"))})</button>` : "",
      bridgeOpt ? `<button type="button" class="dep-chip active" onclick="updateVehicleField('${v.id}', {target_soc:${bridgeOpt.bridge_target_soc}})">🔋 Lad kun til ${bridgeOpt.bridge_target_soc} % (midlertidigt)</button>` : "",
      (stretchAdv && stretchAdv.recommended && Math.round(v.target_soc || 80) !== stretchAdv.suggested_soc) ? `<button type="button" class="dep-chip active" onclick="updateVehicleField('${v.id}', {target_soc:${stretchAdv.suggested_soc}})">🔋 Sæt mål til ${stretchAdv.suggested_soc} %</button>` : "",
      stratNow !== "daily" ? `<button type="button" class="dep-chip active" onclick="updateVehicleField('${v.id}', {plan_strategy:'daily'})">⚡ Skift tilbage til i morgen kl. ${escapeHtml(readyTimeTomorrow(v, "06:15"))}</button>` : "",
      `<button type="button" class="dep-chip" onclick="openWeekScheduleTab(); setTimeout(()=>document.getElementById('cm-profiles-bar')?.scrollIntoView({behavior:'smooth'}),120)">⚙️ Opsæt Skema 1 / 2 (lige/ulige uger)</button>`,
    ].filter(Boolean).join("") : "";
    const profs = Array.isArray(adv.profiles) ? adv.profiles : [];
    const rotMode = adv.rotation_mode || "auto_week";
    const isoWk = adv.current_iso_week || "";
    const profBarHtml = profs.length > 1 ? `
      <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center;padding-top:2px">
        <button type="button" class="dep-chip ${rotMode === "auto_week" ? "active" : ""}" style="font-size:11px;padding:3px 9px" onclick="switchCommuteProfile('${v.id}', 'auto_week', null)">🔄 Auto (uge ${isoWk} · ${isoWk % 2 === 0 ? "lige" : "ulige"})</button>
        ${profs.map((p) => {
          const isAct = p.id === adv.active_profile_id;
          const wkTag = p.weeks === "odd" ? " · ulige" : (p.weeks === "even" ? " · lige" : "");
          return `<button type="button" class="dep-chip ${rotMode === "manual" && isAct ? "active" : ""}" style="font-size:11px;padding:3px 9px;${isAct && rotMode === "auto_week" ? "border-color:rgba(74,222,128,.65);color:var(--tx-bbf7d0)" : ""}" onclick="switchCommuteProfile('${v.id}', 'manual', '${p.id}')">📍 ${escapeHtml(p.name)} (${Math.round(p.round_trip_km)} km${wkTag})</button>`;
        }).join("")}
      </div>
    ` : "";
    const skipExp = v.skip_expensive_advice || null;
    const sesTarget = v.session_target_soc != null ? Math.round(Number(v.session_target_soc)) : null;
    const skipExpHtml = !isPlugged ? "" : (sesTarget != null ? `
      <div style="padding:8px 11px;border-radius:10px;background:rgba(34,197,94,.14);border:1px solid rgba(74,222,128,.38);display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--tx-bbf7d0)">
        <span>🎯 <strong>Kun denne opladning:</strong> Lader til <strong>${sesTarget} %</strong> (vender automatisk tilbage til ${Math.round(v.target_soc || 100)} % når kablet tages ud).</span>
        <button type="button" class="dep-chip" onclick="updateVehicleField('${v.id}', {session_target_soc:null})">✕ Fortryd (lad til ${Math.round(v.target_soc || 100)} %)</button>
      </div>
    ` : (skipExp ? `
      <div style="padding:9px 11px;border-radius:10px;background:rgba(245,158,11,.13);border:1px solid rgba(251,191,36,.42);display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--tx-fde68a)">
        <span>${escapeHtml(skipExp.text)}</span>
        <button type="button" class="dep-chip active" onclick="updateVehicleField('${v.id}', {session_target_soc:${skipExp.skip_target_soc}})">✂️ Nøjes med ${skipExp.skip_target_soc} % denne gang (spar ${String(skipExp.saved_kr).replace(".", ",")} kr)</button>
      </div>
    ` : ""));
    const assistantHtml = `
      <div style="margin-bottom:10px;padding:12px 14px;border-radius:14px;background:linear-gradient(135deg,rgba(14,165,233,.14),rgba(34,197,94,.10));border:1px solid rgba(56,189,248,.34);display:grid;gap:7px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
          <strong style="font-size:13px;color:var(--tx-f8fafc)">🧭 Din Lade-assistent${profs.length > 1 && adv.active_profile_name ? ` · <span style="color:var(--tx-7dd3fc)">${escapeHtml(adv.active_profile_name)}</span>` : ""}</strong>
          <span class="muted small">${!isPlugged ? "Ikke tilsluttet" : (stratNow === "daily" ? `Standard: klar i morgen kl. ${escapeHtml(readyTimeTomorrow(v, "06:15"))}` : `Aktiv strategi: ${stratNow === "week_cheapest" ? "⭐ Uge-Billigst" : "🛡️ Uge-Tryg"}`)} · Kan vente ${adv.can_wait_days} dage</span>
        </div>
        ${isPlugged ? profBarHtml : ""}
        <div style="font-size:13px;color:var(--tx-e2e8f0);line-height:1.45">${escapeHtml(adv.headline)}</div>
        ${skipExpHtml}
        ${askSkipHtml}
        ${isPlugged && bridgeOpt ? `<div style="font-size:12px;color:var(--tx-fde68a);line-height:1.4">${escapeHtml(bridgeOpt.text)}</div>` : ""}
        ${isPlugged && stretchAdv ? `<div style="font-size:12px;color:${stretchAdv.recommended ? "#bbf7d0" : "#cbd5e1"};line-height:1.4">${escapeHtml(stretchAdv.text)}</div>` : ""}
        ${assistantActions ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:2px">${assistantActions}</div>` : ""}
      </div>
    `;
    const estBanner = (isPlugged && adv.planned_charge_applied) ? `
      <div style="margin-bottom:8px;padding:8px 11px;border-radius:10px;background:rgba(56,189,248,.12);border:1px solid rgba(56,189,248,.35);font-size:12px;color:var(--tx-e0f2fe);display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
        <span>⚡ <strong>Estimat efter planlagt ladning i nat</strong> (${adv.planned_from_soc} % → <strong>${adv.planned_to_soc} %</strong> · +${String(adv.planned_kwh).replace(".", ",")} kWh · ca. ${Math.round(adv.planned_cost)} kr)</span>
        <span class="muted small">Før ladning (${adv.planned_from_soc} %): tryg ${adv.baseline_comfort_wait_days ?? "–"} dage${adv.baseline_tomorrow_soc != null ? ` · i morgen ${adv.baseline_tomorrow_soc} %` : ""}</span>
      </div>
    ` : "";
    stripEl.innerHTML = `${estBanner}${assistantHtml}<div class="commute-days-grid">${daysHtml}</div>`;
  }
  if (foldSum) {
    foldSum.textContent = safeOpt?.day_name
      ? `· Tryg: ${safeOpt.day_name.toLowerCase()} kl. ${safeOpt.hour} (${safeOpt.price?.toFixed(2).replace(".", ",")} kr) · Billigst: ${cheapOpt?.day_name?.toLowerCase() || ""}`
      : `· ${adv.round_trip_km} km/dag`;
  }

  // Preserve Leaflet map across 10s ticks if already rendered with same route
  if (_commuteMap && mapKey && mapKey === _commuteMapKey && document.getElementById("commute-map")) {
    const headSub = document.getElementById("cm-adv-sub");
    const box = document.getElementById("cm-adv-headline");
    const tiers = document.getElementById("cm-adv-tiers");
    if (headSub) headSub.innerHTML = `${adv.dest_label ? `Destination: ${adv.dest_label} · ` : ""}Kan vente op til <strong>${adv.can_wait_days} dage</strong> (reserve rammes: ${adv.must_charge_day})`;
    if (box) { box.className = `explain-box ${cls}`; box.innerHTML = `<span>${adv.headline}</span>`; }
    if (tiers && optionsHtml) tiers.outerHTML = optionsHtml;
    return;
  }

  el.innerHTML = `
    <div class="card-head">
      <div>
        <h2>🧭 Pendler- &amp; Lade-rådgiver (${adv.round_trip_km} km/dag · ~${adv.kwh_per_day} kWh${adv.duration_min ? ` · ${adv.duration_min} min hver vej` : ""})</h2>
        <p class="muted small" id="cm-adv-sub">${adv.dest_label ? `Destination: ${adv.dest_label} · ` : ""}Kan vente op til <strong>${adv.can_wait_days} dage</strong> (reserve rammes: ${adv.must_charge_day})</p>
      </div>
      <button type="button" class="btn ghost small" onclick="openWeekScheduleTab()">⚙️ Redigér</button>
    </div>
    <div id="cm-adv-headline" class="explain-box ${cls}" style="margin-top:8px">
      <span>${adv.headline}</span>
    </div>
    ${optionsHtml}
    ${smartTipsHtml}
    <div class="commute-map-grid">
      <div id="commute-map" class="commute-map-box">
        ${hasCoords ? "" : `<div class="muted small" style="padding:16px">Klik <strong>Redigér → 🔍 Beregn rute</strong> for at tegne din køretur på kortet.</div>`}
      </div>
      <div class="commute-compare-box">
        <div class="cm-kpi-pair">
          <div class="cm-kpi">
            <span>Forventet forbrug ${adv.weather_active ? "(vejr-justeret)" : ""}</span>
            <strong style="color:var(--tx-38bdf8)">${adv.expected_wh_per_km} Wh/km</strong>
            <div class="muted" style="font-size:10.5px">${String(adv.kwh_per_day).replace(".", ",")} kWh/dag${adv.preheat_enabled ? " · inkl. varme" : ""}</div>
          </div>
          <div class="cm-kpi">
            <span>Faktisk gns. (seneste dage)</span>
            <strong style="color:var(--tx-4ade80)">${adv.actual_avg_wh_per_km ? adv.actual_avg_wh_per_km + " Wh/km" : "–"}</strong>
            <div class="muted" style="font-size:10.5px">${adv.actual_avg_wh_per_km ? ((adv.actual_avg_wh_per_km * adv.round_trip_km) / 1000).toFixed(1).replace(".", ",") + " kWh / dag" : "Beregnes fra ture"}</div>
          </div>
        </div>
        <div class="muted small" style="margin-top:2px"><strong>Faktisk kørsel &amp; forbrug de seneste dage:</strong></div>
        ${adv.learning?.active ? `<div class="muted" style="font-size:11px;color:var(--tx-7dd3fc)">🧠 Selvlært fra <strong>${adv.learning.trips_used} ture</strong> (${adv.learning.route_matches} på ruten): ${adv.learning.wh_at_18c} Wh/km @18°C → ${adv.learning.wh_at_0c} Wh/km @0°C</div>` : ""}
        <div class="cm-actual-list">${actualRows}</div>
      </div>
    </div>
  `;

  if (hasCoords && typeof L !== "undefined") {
    const mapEl = document.getElementById("commute-map");
    if (mapEl) {
      if (_commuteMap) { try { _commuteMap.remove(); } catch {} _commuteMap = null; }
      _commuteMap = L.map(mapEl, { zoomControl: true, attributionControl: false });
      const satBase = L.tileLayer(
        "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        { maxZoom: 18 }
      );
      const satLabels = L.tileLayer(
        "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}",
        { maxZoom: 18 }
      );
      const satGroup = L.layerGroup([satBase, satLabels]);
      const osmLayer = L.tileLayer(
        "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        { maxZoom: 18 }
      );
      const darkLayer = L.tileLayer(
        // CARTO's dark tiles now need an API key, so the dark map is the street map, darkened in CSS.
        "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        { maxZoom: 18, className: "evl-tiles-dark" }
      );
      const savedStyle = localStorage.getItem("evl_map_style") || "sat";
      (savedStyle === "osm" ? osmLayer : savedStyle === "dark" ? darkLayer : satGroup).addTo(_commuteMap);
      L.control.layers(
        { "🛰️ Satellit": satGroup, "🗺️ Vejkort": osmLayer, "🌑 Mørk": darkLayer },
        null,
        { position: "topright", collapsed: true }
      ).addTo(_commuteMap);
      _commuteMap.on("baselayerchange", (e) => {
        const k = e.name.includes("Vejkort") ? "osm" : e.name.includes("Mørk") ? "dark" : "sat";
        localStorage.setItem("evl_map_style", k);
      });

      // Double stroke (dark halo + bright route) so route pops on both satellite and street map
      L.polyline(adv.route_coords, { color: "#0f172a", weight: 7.5, opacity: 0.75 }).addTo(_commuteMap);
      const poly = L.polyline(adv.route_coords, { color: "#38bdf8", weight: 4.5, opacity: 0.98 }).addTo(_commuteMap);
      const startPt = adv.route_coords[0];
      const endPt = adv.route_coords[adv.route_coords.length - 1];
      L.circleMarker(startPt, { radius: 8, fillColor: "#38bdf8", color: "#fff", weight: 2.5, fillOpacity: 1 }).bindPopup(`🏠 ${adv.home_label}`).addTo(_commuteMap);
      L.circleMarker(endPt, { radius: 8, fillColor: "#22c55e", color: "#fff", weight: 2.5, fillOpacity: 1 }).bindPopup(`🏢 ${adv.dest_label}`).addTo(_commuteMap);
      _commuteMap.fitBounds(poly.getBounds(), { padding: [28, 28] });
      _commuteMapKey = mapKey;
      const foldEl = document.getElementById("commute-fold");
      if (foldEl && !foldEl._mapResizeBound) {
        foldEl._mapResizeBound = true;
        foldEl.addEventListener("toggle", () => {
          if (foldEl.open && _commuteMap) {
            setTimeout(() => { _commuteMap.invalidateSize(); _commuteMap.fitBounds(poly.getBounds(), { padding: [28, 28] }); }, 120);
          }
        });
      }
      setTimeout(() => {
        if (_commuteMap) {
          _commuteMap.invalidateSize();
          _commuteMap.fitBounds(poly.getBounds(), { padding: [28, 28] });
        }
      }, 200);
    }
  }
}

function renderTyresOverview() {
  const el = document.getElementById("tyres-overview-card");
  const sumEl = document.getElementById("tyres-fold-sum");
  if (!el) return;
  const ts = historySummary?.tyres_summary || {};
  const sets = Array.isArray(ts.sets) ? ts.sets : [];
  const active = sets.find((s) => s.active) || sets[0] || null;
  if (sumEl) {
    sumEl.textContent = active
      ? `· ${active.kind === "winter" ? "❄️" : "☀️"} ${escapeHtml(active.name)} · ${Number(active.km_total || 0).toLocaleString("da-DK")} km${active.wh_per_km ? ` · ${active.wh_per_km} Wh/km` : ""}`
      : "· Ingen dæksæt";
  }
  if (!sets.length) {
    el.innerHTML = `<div class="muted small">Ingen dæksæt registreret endnu.</div>`;
    return;
  }
  const colors = { frost: "#60a5fa", cold: "#38bdf8", cool: "#2dd4bf", mild: "#4ade80", warm: "#facc15" };
  el.innerHTML = sets.map((s) => {
    const ico = s.kind === "winter" ? "❄️" : (s.kind === "all_season" ? "🌦️" : "☀️");
    const bands = Array.isArray(s.temp_bands) ? s.temp_bands : [];
    const maxWh = Math.max(180, ...bands.map((b) => Number(b.wh_per_km) || 0));
    const refWarm = bands[bands.length - 1]?.wh_per_km || null;
    const bandsHtml = bands.length ? `
      <div class="tb-box">
        <div class="muted small" style="margin-bottom:6px"><strong>🌡️ Forbrug efter udetemperatur (Wh/km)</strong></div>
        ${bands.map((b) => {
          const pct = Math.min(100, Math.round((b.wh_per_km / maxWh) * 100));
          const diff = refWarm && b.key !== bands[bands.length - 1].key ? Math.round(((b.wh_per_km - refWarm) / refWarm) * 100) : null;
          return `<div class="tb-row">
            <span>${b.icon} ${b.label}</span>
            <div class="tb-track"><div class="tb-fill" style="width:${pct}%;background:${colors[b.key] || "#38bdf8"}"></div></div>
            <span><strong>${b.wh_per_km} Wh/km</strong>${diff != null ? ` <small style="color:${diff > 0 ? "#fb923c" : "#4ade80"}">(${diff >= 0 ? "+" : ""}${diff}%)</small>` : ""} <small class="muted">· ${Math.round(b.km)} km</small></span>
          </div>`;
        }).join("")}
      </div>` : "";
    return `
      <div class="cm-tier-card ${s.active ? "safe" : ""}" style="margin-bottom:10px">
        <div class="cm-tier-top">
          <strong>${ico} ${escapeHtml(s.name)}${s.rim_inch ? ` · ${s.rim_inch}"` : ""}</strong>
          <span>${s.active ? `<span class="cm-tier-badge cheapest">Aktiv</span>` : ""}</span>
        </div>
        <div class="muted small" style="margin-top:4px">
          Kørt: <strong>${Number(s.km_total || 0).toLocaleString("da-DK")} km</strong> · Forbrug: <strong style="color:var(--tx-38bdf8)">${s.wh_per_km ? `${s.wh_per_km} Wh/km` : "–"}</strong> · Ture: <strong>${s.trips || 0}</strong>${s.avg_temp_c != null ? ` · Gns. temp: <strong>${s.avg_temp_c} °C</strong>` : ""}
        </div>
        ${bandsHtml}
        ${s.note ? `<div class="muted small" style="margin-top:6px">📝 ${escapeHtml(s.note)}</div>` : ""}
      </div>
    `;
  }).join("");
}

const CAR_COLORS = [
  ["#f1f5f9", "Pearl White"],
  ["#94a3b8", "Quicksilver"],
  ["#475569", "Midnight Grey"],
  ["#1e293b", "Solid Black"],
  ["#2563eb", "Deep Blue"],
  ["#dc2626", "Ultra Red"],
  ["#15803d", "Forest Green"],
  ["#c2410c", "Copper Bronze"],
];

function applyHaMode(ha) {
  const connected = !!(ha && ha.connected);
  window.haConnected = connected;
  const pill = document.getElementById("pill-ha-mode");
  if (pill) {
    pill.textContent = connected ? "🏠 HA forbundet" : "🟢 Selvstændig drift";
    pill.className = "pill " + (connected ? "ha-on" : "standalone");
    pill.title = ha?.message || "";
  }
  const sBadge = document.getElementById("settings-ha-badge");
  if (sBadge) {
    sBadge.textContent = connected ? "HA forbundet" : (ha?.configured ? "HA offline (selvstændig)" : "Selvstændig uden HA");
    sBadge.className = "pill " + (connected ? "ha-on" : "standalone");
  }
  document.querySelectorAll(".ha-only").forEach((el) => {
    el.classList.toggle("ha-hidden", !connected);
  });
}

function renderBatteryVisual(v, soc, isCharging, isPlugged) {
  const pct = Math.max(0, Math.min(100, Number(soc) || 0));
  const targetPct = Math.max(0, Math.min(100, Number(v?.effective_target_soc || v?.target_soc || 80)));
  const fillWidth = Math.round((pct / 100) * 164);
  const targetX = 18 + Math.round((targetPct / 100) * 164);
  const tone = isCharging
    ? ["#10b981", "#34d399", "rgba(16,185,129,0.28)"]
    : (pct < 20
      ? ["#f59e0b", "#fbbf24", "rgba(245,158,11,0.22)"]
      : ["#0284c7", "#38bdf8", "rgba(56,189,248,0.22)"]);
  const uid = "b" + Math.random().toString(36).slice(2, 7);
  const statusTxt = isCharging ? "Lader aktivt" : (isPlugged ? "Kabel tilsluttet" : "Ikke tilsluttet");

  return `
    <div class="batt-visual">
      <svg class="batt-svg" viewBox="0 0 216 96" xmlns="http://www.w3.org/2000/svg" aria-label="Batteri ${pct}%">
        <defs>
          <linearGradient id="${uid}" x1="0%" y1="0%" x2="100%" y2="0%">
            <stop offset="0%" stop-color="${tone[0]}" />
            <stop offset="100%" stop-color="${tone[1]}" />
          </linearGradient>
        </defs>
        <rect x="8" y="14" width="184" height="68" rx="14" fill="rgba(var(--rgb-15-23-42), 0.85)" stroke="rgba(148,163,184,0.35)" stroke-width="2" />
        <rect x="194" y="34" width="10" height="28" rx="4" fill="rgba(148,163,184,0.45)" />
        <rect x="18" y="24" width="164" height="48" rx="9" fill="rgba(255,255,255,0.04)" />
        ${fillWidth > 0 ? `<rect x="18" y="24" width="${fillWidth}" height="48" rx="9" fill="url(#${uid})" class="${isCharging ? "batt-fill-pulse" : ""}" />` : ""}
        <line x1="${targetX}" y1="20" x2="${targetX}" y2="76" stroke="rgba(248,250,252,0.75)" stroke-width="2" stroke-dasharray="3 3" />
        ${isCharging
          ? `<path d="M 106 31 L 94 50 L 103 50 L 99 66 L 113 46 L 104 46 Z" fill="#f8fafc" opacity="0.95" />`
          : `<text x="100" y="54" text-anchor="middle" fill="#f8fafc" font-size="18" font-weight="700">${pct}%</text>`}
      </svg>
      <div class="batt-meta">
        <div class="batt-soc-big">${pct}%</div>
        <div class="muted small">${statusTxt}</div>
        <div class="muted small">Mål: <strong>${Math.round(targetPct)}%</strong>${v?.range_km ? ` · ${Math.round(v.range_km)} km` : ""}</div>
      </div>
    </div>
  `;
}

function fmtDuration(mins) {
  if (mins == null || mins <= 0) return "";
  const h = Math.floor(mins / 60);
  const m = mins % 60;
  return h > 0 ? `om ${h}t ${m}m` : `om ${m} min`;
}

function renderSocGuide(v) {
  const chem = String(v.chemistry || "nmc").toLowerCase();
  if (chem === "lfp") {
    const calDays = Number(v.lfp_calibration_days || 0);
    const daysSince = v.lfp_days_since_full;
    const due = !!v.lfp_calibration_due;
    let statusTxt = "";
    if (calDays <= 0) {
      statusTxt = "Auto-kalibrering er slået fra";
    } else if (due) {
      statusTxt = "⚠️ Kalibrering til 100 % er planlagt næste gang";
    } else if (daysSince != null) {
      const left = Math.max(0, calDays - daysSince);
      statusTxt = `✅ Sidst på 100 % for ${daysSince === 0 ? "i dag" : daysSince + " dag(e) siden"} · næste om ${left} dag(e)`;
    } else {
      statusTxt = "⏳ Afventer første fulde 100 %-kalibrering";
    }
    return `
      <div class="soc-guide ${due ? "due" : ""}">
        <div><strong>🔋 LFP-batteri (anbefaling):</strong> Det er sundt at lade helt op til <strong>100 %</strong> jævnligt (gerne 1× ugentligt). Så kan bilens BMS kalibrere cellerne og vise præcis batteri-% og rækkevidde.</div>
        <div class="soc-guide-row">
          <span>${statusTxt}</span>
          <label style="display:inline-flex;align-items:center;gap:5px;color:var(--tx-94a3b8)">Kalibrér:
            <select onchange="updateVehicleField('${v.id}', {lfp_calibration_days: Number(this.value)})">
              <option value="7" ${calDays === 7 ? "selected" : ""}>Hver 7. dag</option>
              <option value="14" ${calDays === 14 ? "selected" : ""}>Hver 14. dag</option>
              <option value="30" ${calDays === 30 ? "selected" : ""}>Hver 30. dag</option>
              <option value="0" ${calDays === 0 ? "selected" : ""}>Fra</option>
            </select>
          </label>
        </div>
      </div>
    `;
  }
  const highNote = Number(v.target_soc || 80) > 85
    ? `<div class="soc-guide-row"><span>💡 Ved mål over 80 % holder <strong>NMC top-off</strong> batteriet skånsomt på ${Math.round(v.top_up_soc || 80)} % og lader først de sidste % lige før afgang.</span></div>`
    : "";
  return `
    <div class="soc-guide nmc">
      <div><strong>🔋 ${chem.toUpperCase()}-batteri (anbefaling):</strong> Brug <strong>80 %</strong> i hverdagen for længst mulig batterilevetid. Gem <strong>90–100 %</strong> til langture lige inden afgang.</div>
      ${highNote}
    </div>
  `;
}

function renderBatteryBar(ch, v, soc, isCharging, isPlugged) {
  const pct = Math.max(0, Math.min(100, Math.round(soc || 0)));
  const tgt = Math.max(0, Math.min(100, Math.round(v.effective_target_soc || 80)));
  const cap = Number(v.capacity_kwh || 60);
  const storedKwh = (pct / 100) * cap;
  const sessionKwh = Number(ch.energy_kwh || 0);
  const remBatt = Number(ch.remaining_battery_kwh ?? Math.max(0, ((tgt - pct) / 100) * cap));
  const remGrid = Number(ch.remaining_grid_kwh ?? remBatt / 0.9);
  const finishTxt = ch.estimated_finish_at ? `kl. ${fmtTime(ch.estimated_finish_at)}` : (v.ready_by ? `klar ${readyTime(v)}` : "–");
  const etaSub = ch.eta_minutes ? fmtDuration(ch.eta_minutes) : (remBatt <= 0.1 ? "Mål nået" : "Afventer start");
  const powerKw = (Number(ch.power_w || 0) / 1000).toFixed(2).replace(".", ",");
  const solarKw = (Number(ch.solar_power_w || 0) / 1000).toFixed(1).replace(".", ",");
  const gridKw = (Number(ch.grid_power_w || 0) / 1000).toFixed(1).replace(".", ",");
  const effPct = ch.efficiency_pct != null ? `${ch.efficiency_pct} %` : "90 %";
  const lossW = ch.charging_loss_w ? `${Math.round(ch.charging_loss_w)} W tab` : "standby";

  return `
    <div class="batt-bar-panel ${isCharging ? "is-charging" : ""}">
      <div class="batt-bar-top">
        <div>
          <span class="batt-soc-big">${pct} %</span>
          <span class="muted small" style="margin-left:6px">${storedKwh.toFixed(1).replace(".", ",")} / ${cap.toFixed(0)} kWh${v.range_km ? ` · ${Math.round(v.range_km)} km` : ""}</span>
        </div>
        <span class="muted small">${isCharging ? "⚡ Lader aktivt" : (isPlugged ? "🔌 Tilsluttet" : "Ikke tilsluttet")} · Mål <strong style="color:var(--tx-facc15)">${tgt} %</strong></span>
      </div>
      <div class="batt-bar-track">
        <div class="batt-bar-fill ${isCharging ? "is-charging" : ""}" style="width:${pct}%"></div>
        <div class="batt-bar-target" style="left:${tgt}%" title="Mål: ${tgt} %"></div>
        <span class="batt-bar-target-lbl">Mål ${tgt}%</span>
      </div>
      <div class="charge-telemetry-grid">
        <div class="ct-cell">
          <span>Ladet på nu</span>
          <strong style="color:var(--tx-4ade80)">${sessionKwh.toFixed(2).replace(".", ",")} kWh</strong>
          <small>Denne session</small>
        </div>
        <div class="ct-cell">
          <span>Mangler til ${tgt}%</span>
          <strong>${remBatt.toFixed(1).replace(".", ",")} kWh</strong>
          <small>~${remGrid.toFixed(1).replace(".", ",")} kWh inkl. tab</small>
        </div>
        <div class="ct-cell">
          <span>Forventet færdig</span>
          <strong style="color:var(--tx-38bdf8)">${finishTxt}</strong>
          <small>${etaSub}</small>
        </div>
        <div class="ct-cell">
          <span>Ladeeffekt nu</span>
          <strong>${isCharging ? `${powerKw} kW` : "0,00 kW"}</strong>
          <small>${ch.current_a} A · ${ch.active_phases || ch.phases} faser</small>
        </div>
        <div class="ct-cell">
          <span>Effektivitet &amp; tab</span>
          <strong>${effPct}</strong>
          <small>${lossW}</small>
        </div>
        <div class="ct-cell">
          <span>${isCharging ? "Kilde (Sol / Net)" : (isPlugged ? "Næste ladning" : "Hvis sat til")}</span>
          <strong>${isCharging ? `☀️ ${solarKw} / 🔌 ${gridKw} kW` : (!isPlugged && v.next_start ? `${fmtTime(v.next_start)}–${fmtTime(v.next_end)}` : fmtTime(v.next_start))}</strong>
          <small>${v.planned_cost != null ? `Plan pris: ${v.planned_cost.toFixed(2).replace(".", ",")} kr` : "Ingen aktiv plan"}</small>
        </div>
      </div>
    </div>
  `;
}

function renderEnergyFlow(s) {
  const wrap = document.getElementById("energy-flow");
  if (!wrap) return;
  const hasSolar = s.has_solar === true || Number(s.pv_w || 0) > 5;
  const hasBattery = s.has_battery === true || s.battery_soc != null;
  const pv = Math.max(0, Number(s.pv_w || 0));
  const house = Math.max(0, Number(s.house_w || 0));
  const car = Math.max(0, Number(s.charger_total_w || 0));
  const grid = Number(s.grid_w || 0); // + import, - export
  const batt = Number(s.battery_w || 0); // + charging, - discharging
  const battSocNum = s.battery_soc != null ? Math.max(0, Math.min(100, Math.round(s.battery_soc))) : null;
  const totalLoad = house + car;
  const gridImport = Math.max(0, grid);
  const selfSuff = totalLoad > 50 ? Math.max(0, Math.min(100, Math.round(((totalLoad - gridImport) / totalLoad) * 100))) : (pv > 50 ? 100 : 0);

  const sumEl = document.getElementById("flow-summary");
  if (sumEl) {
    sumEl.innerHTML = hasSolar
      ? `Selvforsyning: <strong style="color:var(--tx-4ade80)">${selfSuff} %</strong> · Samlet forbrug: <strong>${fmtW(totalLoad)}</strong>`
      : `Samlet forbrug: <strong>${fmtW(totalLoad)}</strong> · Hus: <strong>${fmtW(house)}</strong> · Elbil: <strong style="color:var(--tx-4ade80)">${fmtW(car)}</strong>`;
  }

  const pvOn = hasSolar && pv > 30;
  const gridOn = Math.abs(grid) > 30;
  const gridExport = grid < -30;
  const carOn = car > 30;
  const battOn = hasBattery && Math.abs(batt) > 30;
  const battDis = batt < -30;
  const gridCol = gridExport ? "#34d399" : "#fb923c";
  const firstVeh = Object.values(state?.vehicles || {})[0];
  const carSoc = firstVeh ? Math.round(firstVeh.soc || 0) : null;

  const speed = (w) => {
    const a = Math.abs(w);
    return a > 6000 ? "1.0s" : a > 2500 ? "1.4s" : a > 800 ? "1.9s" : "2.6s";
  };

  const stream = (pathD, active, color, watts, rev = false) => {
    const dur = speed(watts);
    const revAttr = rev ? 'keyPoints="1;0" keyTimes="0;1" calcMode="linear"' : "";
    return `
      <path d="${pathD}" fill="none" stroke="rgba(148,163,184,0.14)" stroke-width="5" stroke-linecap="round" />
      ${active ? `
        <path d="${pathD}" fill="none" stroke="${color}" stroke-width="2.5" stroke-opacity="0.65" stroke-linecap="round" />
        <circle r="4.5" fill="${color}" filter="url(#orbGlow)">
          <animateMotion dur="${dur}" repeatCount="indefinite" ${revAttr} path="${pathD}" />
        </circle>
        <circle r="2.2" fill="#ffffff">
          <animateMotion dur="${dur}" repeatCount="indefinite" ${revAttr} path="${pathD}" />
        </circle>
        <circle r="3.5" fill="${color}" opacity="0.75">
          <animateMotion dur="${dur}" begin="-${(parseFloat(dur) / 2).toFixed(2)}s" repeatCount="indefinite" ${revAttr} path="${pathD}" />
        </circle>
      ` : ""}
    `;
  };

  const ringArc = (r, pct) => {
    const c = 2 * Math.PI * r;
    const fill = c * (Math.max(0, Math.min(100, pct)) / 100);
    return `stroke-dasharray="${fill.toFixed(1)} ${c.toFixed(1)}"`;
  };

  // Clean 3-node horizontal layout when user has neither solar nor home battery
  if (!hasSolar && !hasBattery) {
    wrap.innerHTML = `
      <svg class="flow-hub-svg" viewBox="0 0 820 150" xmlns="http://www.w3.org/2000/svg">
        <defs>
          <filter id="orbGlow" x="-60%" y="-60%" width="220%" height="220%">
            <feGaussianBlur stdDeviation="3.5" result="b" />
            <feMerge><feMergeNode in="b" /><feMergeNode in="SourceGraphic" /></feMerge>
          </filter>
          <radialGradient id="centerGlow" cx="50%" cy="50%" r="50%">
            <stop offset="0%" stop-color="rgba(56,189,248,0.22)" />
            <stop offset="100%" stop-color="rgba(var(--rgb-15-23-42), 0.9)" />
          </radialGradient>
        </defs>

        ${stream("M 162 75 L 352 75", gridOn, gridCol, grid, gridExport)}
        ${stream("M 468 75 L 658 75", carOn, "#22c55e", car, false)}

        <!-- LEFT: GRID -->
        <g transform="translate(115, 75)">
          <circle r="46" fill="rgba(var(--rgb-15-23-42), 0.92)" stroke="${gridOn ? gridCol : "rgba(148,163,184,0.22)"}" stroke-width="${gridOn ? "2.5" : "1.5"}" />
          <text y="-16" text-anchor="middle" font-size="18">🔌</text>
          <text y="6" text-anchor="middle" fill="${gridCol}" font-size="10.5" font-weight="700">ELNET</text>
          <text y="25" text-anchor="middle" fill="#f8fafc" font-size="14" font-weight="800">${fmtW(Math.abs(grid))}</text>
        </g>

        <!-- CENTER: HOUSE -->
        <g transform="translate(410, 75)">
          <circle r="56" fill="url(#centerGlow)" stroke="rgba(56,189,248,0.45)" stroke-width="2.5" />
          <text y="-18" text-anchor="middle" font-size="19">🏠</text>
          <text y="3" text-anchor="middle" fill="#cbd5e1" font-size="10.5" font-weight="700">HUSFORBRUG</text>
          <text y="23" text-anchor="middle" fill="#f8fafc" font-size="16" font-weight="800">${fmtW(house)}</text>
          <text y="39" text-anchor="middle" fill="#94a3b8" font-size="10">${s.phase_a ? s.phase_a.join(" / ") + " A" : "Hovedmåler"}</text>
        </g>

        <!-- RIGHT: EV CHARGER -->
        <g transform="translate(705, 75)">
          <circle r="46" fill="rgba(var(--rgb-15-23-42), 0.92)" stroke="rgba(148,163,184,0.2)" stroke-width="4" />
          ${carSoc != null ? `<circle r="46" fill="none" stroke="${carOn ? "#22c55e" : "#38bdf8"}" stroke-width="4" stroke-linecap="round" transform="rotate(-90)" ${ringArc(46, carSoc)} />` : ""}
          <text y="-16" text-anchor="middle" font-size="18">🚗</text>
          <text y="6" text-anchor="middle" fill="#4ade80" font-size="10.5" font-weight="700">ELBIL ${carSoc != null ? carSoc + "%" : ""}</text>
          <text y="25" text-anchor="middle" fill="#f8fafc" font-size="14" font-weight="800">${fmtW(car)}</text>
        </g>
      </svg>
    `;
    return;
  }

  wrap.innerHTML = `
    <svg class="flow-hub-svg" viewBox="0 0 820 270" xmlns="http://www.w3.org/2000/svg">
      <defs>
        <filter id="orbGlow" x="-60%" y="-60%" width="220%" height="220%">
          <feGaussianBlur stdDeviation="3.5" result="b" />
          <feMerge><feMergeNode in="b" /><feMergeNode in="SourceGraphic" /></feMerge>
        </filter>
        <radialGradient id="centerGlow" cx="50%" cy="50%" r="50%">
          <stop offset="0%" stop-color="rgba(56,189,248,0.22)" />
          <stop offset="100%" stop-color="rgba(var(--rgb-15-23-42), 0.9)" />
        </radialGradient>
      </defs>

      <!-- Curved Energy Paths: Left(Sources) -> Center(House Hub) -> Right(Consumers) -->
      ${hasSolar ? stream("M 145 72 C 250 72 285 126 356 132", pvOn, "#facc15", pv, false) : ""}
      ${stream("M 145 198 C 250 198 285 144 356 138", gridOn, gridCol, grid, gridExport)}
      ${stream("M 464 132 C 535 126 570 72 675 72", carOn, "#22c55e", car, false)}
      ${hasBattery ? stream("M 464 138 C 535 144 570 198 675 198", battOn, "#38bdf8", batt, battDis) : ""}

      <!-- TOP-LEFT: SOLAR -->
      ${hasSolar ? `
      <g transform="translate(95, 72)">
        <circle r="44" fill="rgba(var(--rgb-15-23-42), 0.9)" stroke="${pvOn ? "#facc15" : "rgba(148,163,184,0.22)"}" stroke-width="${pvOn ? "2.5" : "1.5"}" />
        <text y="-15" text-anchor="middle" font-size="18">☀️</text>
        <text y="6" text-anchor="middle" fill="#fde047" font-size="10.5" font-weight="700">SOLCELLER</text>
        <text y="24" text-anchor="middle" fill="#f8fafc" font-size="13.5" font-weight="800">${fmtW(pv)}</text>
      </g>` : ""}

      <!-- BOTTOM-LEFT: GRID -->
      <g transform="translate(95, 198)">
        <circle r="44" fill="rgba(var(--rgb-15-23-42), 0.9)" stroke="${gridOn ? gridCol : "rgba(148,163,184,0.22)"}" stroke-width="${gridOn ? "2.5" : "1.5"}" />
        <text y="-15" text-anchor="middle" font-size="17">🔌</text>
        <text y="6" text-anchor="middle" fill="${gridCol}" font-size="10.5" font-weight="700">${gridExport ? "EKSPORT" : "ELNET"}</text>
        <text y="24" text-anchor="middle" fill="#f8fafc" font-size="13.5" font-weight="800">${fmtW(Math.abs(grid))}</text>
      </g>

      <!-- CENTER: HOUSE HUB WITH SELF-SUFFICIENCY RING -->
      <g transform="translate(410, 135)">
        <circle r="56" fill="url(#centerGlow)" stroke="rgba(148,163,184,0.18)" stroke-width="5" />
        <circle r="56" fill="none" stroke="#34d399" stroke-width="5" stroke-linecap="round" transform="rotate(-90)" ${ringArc(56, selfSuff)} />
        <text y="-18" text-anchor="middle" font-size="18">🏠</text>
        <text y="2" text-anchor="middle" fill="#cbd5e1" font-size="10.5" font-weight="700">HUSFORBRUG</text>
        <text y="21" text-anchor="middle" fill="#f8fafc" font-size="16" font-weight="800">${fmtW(house)}</text>
        <text y="37" text-anchor="middle" fill="#4ade80" font-size="10">${selfSuff}% selvforsynet</text>
      </g>

      <!-- TOP-RIGHT: EV CHARGER -->
      <g transform="translate(725, 72)">
        <circle r="44" fill="rgba(var(--rgb-15-23-42), 0.9)" stroke="rgba(148,163,184,0.2)" stroke-width="4" />
        ${carSoc != null ? `<circle r="44" fill="none" stroke="${carOn ? "#22c55e" : "#38bdf8"}" stroke-width="4" stroke-linecap="round" transform="rotate(-90)" ${ringArc(44, carSoc)} />` : ""}
        <text y="-15" text-anchor="middle" font-size="17">🚗</text>
        <text y="6" text-anchor="middle" fill="#4ade80" font-size="10.5" font-weight="700">ELBIL ${carSoc != null ? carSoc + "%" : ""}</text>
        <text y="24" text-anchor="middle" fill="#f8fafc" font-size="13.5" font-weight="800">${fmtW(car)}</text>
      </g>

      <!-- BOTTOM-RIGHT: HOME BATTERY -->
      ${hasBattery ? `
      <g transform="translate(725, 198)">
        <circle r="44" fill="rgba(var(--rgb-15-23-42), 0.9)" stroke="rgba(148,163,184,0.2)" stroke-width="4" />
        ${battSocNum != null ? `<circle r="44" fill="none" stroke="#38bdf8" stroke-width="4" stroke-linecap="round" transform="rotate(-90)" ${ringArc(44, battSocNum)} />` : ""}
        <text y="-15" text-anchor="middle" font-size="17">${s.battery_grid_locked ? "🔒" : "🔋"}</text>
        <text y="6" text-anchor="middle" fill="#7dd3fc" font-size="10.5" font-weight="700">BATTERI ${battSocNum != null ? battSocNum + "%" : ""}</text>
        <text y="24" text-anchor="middle" fill="#f8fafc" font-size="13.5" font-weight="800">${fmtW(Math.abs(batt))}</text>
      </g>` : ""}
    </svg>
  `;
}

let chartRangeHours = 24;
let chartResolution = "15m";
document.querySelectorAll("#chart-range-pills button").forEach((btn) => {
  btn.onclick = () => {
    chartRangeHours = Number(btn.dataset.hours || 24);
    document.querySelectorAll("#chart-range-pills button").forEach((b) => b.classList.toggle("active", b === btn));
    renderPriceChart();
  };
});
document.querySelectorAll("#chart-res-pills button").forEach((btn) => {
  btn.onclick = () => {
    chartResolution = btn.dataset.res || "15m";
    document.querySelectorAll("#chart-res-pills button").forEach((b) => b.classList.toggle("active", b === btn));
    renderPriceChart();
  };
});

function renderPriceChart() {
  const el = document.getElementById("price-chart");
  const statsEl = document.getElementById("price-stats");
  const blocksEl = document.getElementById("plan-blocks");
  const headEl = document.getElementById("plan-headline");
  if (!pricesData || !pricesData.slots || !pricesData.slots.length) {
    el.innerHTML = `<div class="muted small">Ingen elpriser hentet endnu.</div>`;
    if (statsEl) statsEl.innerHTML = "";
    return;
  }
  document.getElementById("price-source-label").textContent = priceSourceLabel(pricesData.source);
  const now = Date.now();
  const upcoming = pricesData.slots.filter((s) => new Date(s.end).getTime() > now).slice(0, chartRangeHours * 4);
  if (!upcoming.length) return;

  const is15m = chartResolution === "15m" && chartRangeHours < 168;
  const barsData = [];
  if (is15m) {
    upcoming.forEach((s) => {
      barsData.push({ start: s.start, end: s.end, price: s.price, hoursPerBar: 0.25 });
    });
  } else {
    for (let i = 0; i < upcoming.length; i += 4) {
      const chunk = upcoming.slice(i, i + 4);
      const avg = chunk.reduce((a, b) => a + b.price, 0) / chunk.length;
      barsData.push({
        start: chunk[0].start,
        end: chunk[chunk.length - 1].end,
        price: avg,
        hoursPerBar: chunk.length * 0.25,
      });
    }
  }

  const firstVehicle = Object.values(state?.vehicles || {})[0];
  const blocks = firstVehicle?.blocks || [];
  const advC = firstVehicle?.commute_advice || {};
  const parseWin = (opt) => {
    if (!opt?.date || !opt?.hour) return null;
    const sMs = Date.parse(`${opt.date}T${opt.hour}:00`);
    return Number.isFinite(sMs) ? { s: sMs, e: sMs + 3 * 3600000 } : null;
  };
  const safeWin = parseWin(advC.safe_option);
  const cheapWin = parseWin(advC.cheapest_option);
  const capKwh = Number(firstVehicle?.capacity_kwh || 60);
  let simSoc = Number(firstVehicle?.soc || 50);
  const targetSoc = Number(firstVehicle?.effective_target_soc || 80);
  const priceCap = firstVehicle?.charge_mode === "price_cap" ? Number(firstVehicle.price_cap || 2.0) : null;

  const prices = barsData.map((h) => h.price);
  const maxP = Math.max(...prices, priceCap || 0, 1.0) * 1.15;
  const minP = Math.min(...prices, 0);
  const span = Math.max(maxP - minP, 0.5);
  const avgP = prices.reduce((a, b) => a + b, 0) / prices.length;

  let minSlot = barsData[0], maxSlot = barsData[0];
  barsData.forEach((h) => {
    if (h.price < minSlot.price) minSlot = h;
    if (h.price > maxSlot.price) maxSlot = h;
  });
  const fmtHm = (iso) => {
    const d = new Date(iso);
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  };
  const fmtKr = (v) => `${Number(v).toFixed(2).replace(".", ",")} kr`;

  if (statsEl) {
    const nowSlot = barsData[0];
    statsEl.innerHTML = `
      <div class="pstat"><span>Lige nu (${fmtHm(nowSlot.start)})</span><strong>${fmtKr(nowSlot.price)}/kWh</strong></div>
      <div class="pstat good"><span>Billigst (${fmtHm(minSlot.start)})</span><strong>${fmtKr(minSlot.price)}/kWh</strong></div>
      <div class="pstat warn"><span>Dyrest (${fmtHm(maxSlot.start)})</span><strong>${fmtKr(maxSlot.price)}/kWh</strong></div>
      <div class="pstat"><span>Gennemsnit (${chartRangeHours}t · ${is15m ? "15 min" : "1 time"})</span><strong>${fmtKr(avgP)}/kWh</strong></div>
    `;
  }

  const todayDay = new Date(now).getDate();
  const planEndMs = blocks.length ? Math.max(...blocks.map((b) => new Date(b.end).getTime())) : 0;
  const points = barsData.map((h) => {
    const t0 = new Date(h.start).getTime();
    const t1 = new Date(h.end).getTime();
    const matchBlk = blocks.find((b) => new Date(b.start).getTime() < t1 && new Date(b.end).getTime() > t0);
    const isPlanned = Boolean(matchBlk);
    const isThrottled = Boolean(matchBlk && matchBlk.throttled);
    const plannedAmps = matchBlk ? (matchBlk.amps || 16) : 0;
    const plannedKw = matchBlk ? (matchBlk.kw || 11.0) : 0;
    const isWaiting = !isPlanned && planEndMs > now && t0 < planEndMs;
    const isSafe = !!(safeWin && t0 < safeWin.e && t1 > safeWin.s);
    const isCheapest = !!(cheapWin && t0 < cheapWin.e && t1 > cheapWin.s);
    if (isPlanned) {
      const kwStep = isThrottled && plannedKw > 0 ? plannedKw : 11.0;
      simSoc = Math.min(targetSoc, simSoc + (kwStep * h.hoursPerBar * 0.9 / Math.max(capKwh, 1)) * 100);
    }
    const d0 = new Date(h.start);
    return {
      start: fmtHm(h.start),
      end: fmtHm(h.end),
      dayKey: d0.toISOString().slice(0, 10),
      dayShort: d0.toLocaleDateString("da-DK", { weekday: "short" }),
      hourNum: d0.getHours(),
      minNum: d0.getMinutes(),
      tomorrow: d0.getDate() !== todayDay,
      price: h.price,
      isPlanned,
      isThrottled,
      plannedAmps,
      plannedKw,
      isWaiting,
      isSafe,
      isCheapest,
      soc: Math.round(simSoc),
    };
  });

  const firstCh = Object.values(state?.chargers || {})[0];
  const isPlugged = Boolean(firstVehicle?.plugged || (firstCh && firstCh.state && firstCh.state !== "disconnected" && firstCh.state !== "unknown"));
  const curSocDisp = firstVehicle?.soc != null ? Math.round(Number(firstVehicle.soc)) : null;
  const planBannerHtml = isPlugged
    ? `<div style="margin:0 0 8px;padding:7px 11px;border-radius:10px;background:rgba(34,197,94,.12);border:1px solid rgba(74,222,128,.35);font-size:12px;color:var(--tx-bbf7d0);display:flex;align-items:center;gap:8px"><span>🔌 <strong>Tilsluttet</strong> — aktiv ladeplan${blocks.length ? ` (${blocks.length} blokke · klar kl. ${readyTime(firstVehicle)})` : ""}</span></div>`
    : `<div style="margin:0 0 8px;padding:7px 11px;border-radius:10px;background:rgba(245,158,11,.12);border:1px solid rgba(251,191,36,.38);font-size:12px;color:var(--tx-fde68a);display:flex;align-items:center;gap:8px"><span>🔌 <strong>Ikke sat til</strong> — ${blocks.length ? `sæt den til – så lader den kl. ${fmtTime(firstVehicle?.next_start)}–${fmtTime(firstVehicle?.next_end)} (billigst) og er klar kl. ${readyTime(firstVehicle)}. Planen herunder er kun det, der sker, hvis den bliver sat til.` : (curSocDisp != null && curSocDisp >= targetSoc ? `batteriet (${curSocDisp} %) er allerede over målet (${Math.round(targetSoc)} %) — ingen ladning nødvendig i nat` : `viser elpriser og forventet ladevindue hvis du sætter bilen i i dag`)}</span></div>`;

  el.innerHTML = `
    ${planBannerHtml}
    <div class="chart-shell" id="chart-shell">
      <canvas id="plan-canvas" class="chart-canvas-svg"></canvas>
      <div id="chart-tooltip" class="chart-tooltip hidden"></div>
    </div>
    <div class="plan-legend">
      <span><i class="leg-dot" style="background:#22c55e"></i>⚡ Fuld ladning (16 A)</span>
      <span><i class="leg-dot" style="background:#f59e0b"></i>🔽 Reduceret styrke</span>
      <span><i class="leg-dot" style="background:#a78bfa"></i>⏸️ Venter (pause)</span>
      <span><i class="leg-dot" style="background:#7dd3fc"></i>🛡️ Tryg ladning</span>
      <span><i class="leg-dot" style="background:#86efac"></i>⭐ Absolut billigst</span>
      <span><i class="leg-dot" style="background:#a5b4fc"></i>Forventet batteri (%)</span>
    </div>
  `;

  const shell = document.getElementById("chart-shell");
  const canvas = document.getElementById("plan-canvas");
  const tip = document.getElementById("chart-tooltip");
  if (!canvas || !shell) return;

  // The width must come from the laid-out page. Right after the HTML above is inserted (or while the card is still
  // being laid out) clientWidth can be 0; guessing 760 px drew a far too wide chart that then jumped into place.
  const measured = shell.clientWidth || el.clientWidth || (el.parentElement && el.parentElement.clientWidth) || 0;
  if (!measured) {
    if ((renderPriceChart._retry = (renderPriceChart._retry || 0) + 1) <= 20) requestAnimationFrame(() => renderPriceChart());
    return;
  }
  renderPriceChart._retry = 0;
  const cssW = Math.max(280, measured);
  const isNarrow = cssW < 460;
  const cssH = isNarrow ? 210 : 260;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(cssW * dpr);
  canvas.height = Math.round(cssH * dpr);
  canvas.style.width = `${cssW}px`;
  canvas.style.height = `${cssH}px`;

  const padL = isNarrow ? 4 : 52, padR = isNarrow ? 4 : 44, padT = isNarrow ? 16 : 24, padB = isNarrow ? 24 : 32;
  const plotW = cssW - padL - padR;
  const plotH = cssH - padT - padB;
  const stepX = plotW / points.length;
  const yPrice = (p) => padT + plotH - ((p - minP) / span) * plotH;
  const ySoc = (soc) => padT + plotH - (Math.max(0, Math.min(100, soc)) / 100) * plotH;

  const draw = (hoverIdx = -1) => {
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);

    ctx.font = "11px system-ui, -apple-system, sans-serif";
    [0, 0.5, 1].forEach((f) => {
      const y = padT + plotH * (1 - f);
      const pv = minP + span * f;
      ctx.strokeStyle = f === 0 ? cssRgba("--rgb-255-255-255", 0.16) : cssRgba("--rgb-255-255-255", 0.06);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(padL, y);
      ctx.lineTo(cssW - padR, y);
      ctx.stroke();

      if (!isNarrow) {
        ctx.fillStyle = cssVar("--tx-94a3b8");
        ctx.textAlign = "right";
        ctx.fillText(`${pv.toFixed(1).replace(".", ",")} kr`, padL - 8, y + 4);

        ctx.fillStyle = cssVar("--tx-a5b4fc");
        ctx.textAlign = "left";
        ctx.fillText(`${Math.round(f * 100)}%`, cssW - padR + 8, y + 4);
      }
    });

    const ay = yPrice(avgP);
    ctx.save();
    ctx.setLineDash([4, 4]);
    ctx.strokeStyle = "rgba(148,163,184,0.35)";
    ctx.beginPath();
    ctx.moveTo(padL, ay);
    ctx.lineTo(cssW - padR, ay);
    ctx.stroke();
    ctx.restore();

    const yZero = yPrice(0);
    let safeX = null, cheapX = null, prevDk = "";
    points.forEach((pt, i) => {
      const x0 = padL + i * stepX;
      if (prevDk && pt.dayKey !== prevDk) {
        ctx.strokeStyle = "rgba(148,163,184,0.22)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(x0, padT);
        ctx.lineTo(x0, padT + plotH);
        ctx.stroke();
      }
      prevDk = pt.dayKey;

      const gap = is15m ? Math.max(1, stepX * 0.16) : Math.max(1, Math.min(8, stepX * 0.22));
      const bw = Math.max(2, stepX - gap);
      const bx = x0 + gap / 2;
      const by = yPrice(Math.max(pt.price, 0));
      const bh = Math.max(4, Math.abs(yZero - by));
      const topY = Math.min(by, yZero);

      if (pt.isSafe) {
        if (safeX == null) safeX = x0;
        ctx.fillStyle = "rgba(56, 189, 248, 0.24)";
        ctx.fillRect(x0, padT, stepX, plotH);
      }
      if (pt.isCheapest) {
        if (cheapX == null) cheapX = x0;
        ctx.fillStyle = "rgba(74, 222, 128, 0.26)";
        ctx.fillRect(x0, padT, stepX, plotH);
      }
      if (pt.isPlanned) {
        ctx.fillStyle = pt.isThrottled ? "rgba(245, 158, 11, 0.18)" : "rgba(34, 197, 94, 0.14)";
        ctx.fillRect(x0, padT, stepX, plotH);
      } else if (pt.isWaiting) {
        ctx.fillStyle = "rgba(167, 139, 250, 0.08)";
        ctx.fillRect(x0, padT, stepX, plotH);
      }

      const isHov = i === hoverIdx;
      const baseCol = pt.isPlanned
        ? (pt.isThrottled ? "#f59e0b" : "#22c55e")
        : (pt.isWaiting ? "#8b5cf6" : (pt.price <= avgP * 0.85 ? "#38bdf8" : (pt.price >= avgP * 1.18 ? "#f97316" : "#64748b")));

      ctx.fillStyle = baseCol;
      ctx.globalAlpha = isHov ? 1.0 : (pt.isPlanned ? (isPlugged ? 0.92 : 0.68) : (pt.isWaiting ? (isLightTheme() ? 0.6 : 0.42) : 0.62));
      ctx.beginPath();
      if (ctx.roundRect) {
        ctx.roundRect(bx, topY, bw, bh, [5, 5, 2, 2]);
      } else {
        ctx.rect(bx, topY, bw, bh);
      }
      ctx.fill();
      ctx.globalAlpha = 1.0;

      if (pt.isPlanned && !isPlugged) {
        ctx.save();
        ctx.setLineDash([3, 2]);
        ctx.strokeStyle = pt.isThrottled ? "#fcd34d" : "#86efac";
        ctx.lineWidth = 1.2;
        ctx.stroke();
        ctx.restore();
      }

      if (pt.isWaiting) {
        ctx.fillStyle = "rgba(167, 139, 250, 0.75)";
        ctx.fillRect(bx, padT + plotH - 3, bw, 3);
      }

      if (isHov) {
        ctx.strokeStyle = cssVar("--tx-ffffff");
        ctx.lineWidth = 1.5;
        ctx.stroke();
      }

      if (pt.isPlanned && (!is15m || i === 0 || !points[i - 1]?.isPlanned || points[i - 1]?.isThrottled !== pt.isThrottled)) {
        ctx.fillStyle = pt.isThrottled ? "#fcd34d" : "#86efac";
        ctx.font = "11px system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.fillText(pt.isThrottled ? "🔽" : "⚡", x0 + stepX / 2, Math.max(padT + 11, topY - 5));
      }

      const showLbl = chartRangeHours >= 168
        ? (i === 0 || (pt.hourNum === 0 && pt.minNum === 0))
        : (is15m
            ? (i === 0 || (pt.minNum === 0 && pt.hourNum % (chartRangeHours >= 36 ? 4 : (chartRangeHours >= 24 ? 3 : 2)) === 0))
            : (i === 0 || i % (points.length > 26 ? 3 : 2) === 0));
      if (showLbl) {
        ctx.fillStyle = i === 0 ? cssVar("--tx-38bdf8") : cssVar("--tx-94a3b8");
        ctx.font = isNarrow ? "10px system-ui, sans-serif" : "11px system-ui, sans-serif";
        ctx.textAlign = (isNarrow && i === 0) ? "left" : "center";
        const lbl = i === 0 ? "Nu" : (chartRangeHours >= 168 ? pt.dayShort : `${String(pt.hourNum).padStart(2, "0")}:00`);
        ctx.fillText(lbl, (isNarrow && i === 0) ? padL : (x0 + stepX / 2), cssH - (isNarrow ? 8 : 10));
      }
    });

    ctx.font = "bold 10.5px system-ui, sans-serif";
    ctx.textAlign = "left";
    if (safeX != null) {
      ctx.fillStyle = cssVar("--tx-7dd3fc");
      ctx.fillText("🛡️ Tryg", Math.min(cssW - padR - 52, Math.max(padL + 2, safeX)), padT + 12);
    }
    if (cheapX != null) {
      const ly = (safeX != null && Math.abs(cheapX - safeX) < 60) ? padT + 25 : padT + 12;
      ctx.fillStyle = cssVar("--tx-86efac");
      ctx.fillText("⭐ Billigst", Math.min(cssW - padR - 64, Math.max(padL + 2, cheapX)), ly);
    }

    if (priceCap != null) {
      const cy = yPrice(priceCap);
      ctx.save();
      ctx.setLineDash([6, 4]);
      ctx.strokeStyle = "#facc15";
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      ctx.moveTo(padL, cy);
      ctx.lineTo(cssW - padR, cy);
      ctx.stroke();
      ctx.restore();
    }

    ctx.strokeStyle = cssVar("--tx-a5b4fc");
    ctx.lineWidth = 2.4;
    ctx.beginPath();
    points.forEach((pt, i) => {
      const cx = padL + i * stepX + stepX / 2;
      const cy = ySoc(pt.soc);
      if (i === 0) ctx.moveTo(cx, cy);
      else ctx.lineTo(cx, cy);
    });
    ctx.stroke();

    if (hoverIdx >= 0 && points[hoverIdx]) {
      const pt = points[hoverIdx];
      const cx = padL + hoverIdx * stepX + stepX / 2;
      const cy = ySoc(pt.soc);
      ctx.save();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = cssRgba("--rgb-255-255-255", 0.55);
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(cx, padT);
      ctx.lineTo(cx, padT + plotH);
      ctx.stroke();
      ctx.restore();

      ctx.fillStyle = cssVar("--tx-a5b4fc");
      ctx.strokeStyle = cssVar("--bgx-0b1120");
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.arc(cx, cy, 4.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    }
  };

  draw(-1);

  canvas.onmousemove = (ev) => {
    const rect = canvas.getBoundingClientRect();
    const mx = ev.clientX - rect.left;
    if (mx < padL || mx > cssW - padR) {
      tip.classList.add("hidden");
      draw(-1);
      return;
    }
    const idx = Math.max(0, Math.min(points.length - 1, Math.floor((mx - padL) / stepX)));
    const pt = points[idx];
    draw(idx);

    const diffPct = avgP > 0 ? Math.round(((pt.price - avgP) / avgP) * 100) : 0;
    const diffTxt = diffPct === 0 ? "gennemsnit" : (diffPct < 0 ? `${Math.abs(diffPct)}% under gns.` : `${diffPct}% over gns.`);
    tip.innerHTML = `
      <div class="chart-tt-time">${pt.tomorrow ? "I morgen" : "I dag"} kl. ${pt.start} – ${pt.end}</div>
      <div class="chart-tt-row"><span>Elpris</span><strong>${fmtKr(pt.price)}/kWh</strong></div>
      <div class="chart-tt-row"><span>Niveau</span><span class="muted">${diffTxt}</span></div>
      <div class="chart-tt-row"><span>Forventet batteri</span><strong style="color:var(--tx-a5b4fc)">${pt.soc} %</strong></div>
      <div class="chart-tt-badge ${pt.isPlanned ? "plan" : "idle"}" style="${pt.isThrottled ? "background:rgba(245,158,11,.22);color:var(--tx-fcd34d)" : (pt.isWaiting ? "background:rgba(167,139,250,.22);color:var(--tx-ddd6fe)" : "")}">${pt.isPlanned ? (pt.isThrottled ? `🔽 ${isPlugged ? "Reduceret ladning" : "Forventet reduceret ladning"} (~${pt.plannedAmps} A · ${String(pt.plannedKw).replace(".", ",")} kW)` : `⚡ ${isPlugged ? "Fuld ladning" : "Forventet fuld ladning"} (${pt.plannedAmps || 16} A · ${String(pt.plannedKw || 11).replace(".", ",")} kW)`) : (pt.isWaiting ? "⏸️ Venter på billigere strøm (pause i planen)" : "Ikke planlagt i denne periode")}</div>
    `;
    tip.classList.remove("hidden");
    const cx = padL + idx * stepX + stepX / 2;
    const tipW = 225;
    const leftPx = cx + tipW + 18 > cssW ? Math.max(8, cx - tipW - 14) : cx + 14;
    tip.style.left = `${leftPx}px`;
    tip.style.top = `12px`;
  };

  canvas.onmouseleave = () => {
    tip.classList.add("hidden");
    draw(-1);
  };

  if (headEl && firstVehicle) {
    headEl.textContent = !isPlugged
      ? `${escapeHtml(firstVehicle.name)}: Ikke sat til — viser elpriser og hvad der sker, hvis den bliver sat til`
      : (blocks.length
        ? `${escapeHtml(firstVehicle.name)}: ${blocks.length === 1 ? "1 planlagt ladeperiode" : `${blocks.length} planlagte ladeperioder`} · ${fmtNum(firstVehicle.planned_kwh || 0, 1)} kWh · forventet pris ${firstVehicle.planned_cost != null ? fmtKr(firstVehicle.planned_cost) : "–"} · klar kl. ${readyTime(firstVehicle)}`
        : `${escapeHtml(firstVehicle.name)}: Ingen net-ladeblokke planlagt lige nu (mål ${Math.round(targetSoc)} % · tilstand: ${escapeHtml(modeLabelDa(firstVehicle.charge_mode))})`);
  }
  if (blocksEl) {
    blocksEl.classList.toggle("hidden", !isPlugged);
    blocksEl.innerHTML = isPlugged ? blocks.map((b) =>
      `<span class="plan-block-chip">⚡ ${fmtTime(b.start)}–${fmtTime(b.end)} · ${b.kwh} kWh · ${b.cost} kr</span>`
    ).join("") : "";
  }
}

let pendingModeConfirm = null; // { vid, mode, timer }

function getVisibleModes(hasSolar) {
  const all = [
    ["smart", "🧠", "Smart"],
    ["solar_cheapest", "🌤️", "Sol + billigst"],
    ["solar", "☀️", "Kun sol"],
    ["price_cap", "💸", "Prisloft"],
    ["now", "⚡", "Lad nu"],
    ["off", "⏸️", "Fra"],
    ["manual", "🔧", "Manuel"],
  ];
  return hasSolar ? all : all.filter(([k]) => k !== "solar" && k !== "solar_cheapest");
}

window.armOrSetMode = async (vid, mode, isAlreadyActive) => {
  if (isAlreadyActive) return;
  if (pendingModeConfirm && pendingModeConfirm.vid === vid && pendingModeConfirm.mode === mode) {
    clearTimeout(pendingModeConfirm.timer);
    pendingModeConfirm = null;
    await api(`/api/vehicles/${vid}`, { method: "PATCH", body: JSON.stringify({ charge_mode: mode }) });
    await refreshAll();
    return;
  }
  if (pendingModeConfirm) clearTimeout(pendingModeConfirm.timer);
  const timer = setTimeout(() => {
    pendingModeConfirm = null;
    renderDashboard();
  }, 5000);
  pendingModeConfirm = { vid, mode, timer };
  renderDashboard();
};

window.setMode = async (vid, mode) => {
  await api(`/api/vehicles/${vid}`, { method: "PATCH", body: JSON.stringify({ charge_mode: mode }) });
  await refreshAll();
};

window.updateVehicleField = async (vid, patch) => {
  await api(`/api/vehicles/${vid}`, { method: "PATCH", body: JSON.stringify(patch) });
  await refreshAll();
};

window.uploadCarPhoto = async (vid, inputEl) => {
  const file = inputEl.files && inputEl.files[0];
  if (!file) return;
  const fd = new FormData();
  fd.append("file", file);
  const res = await fetch(`${BASE_PATH}/api/vehicles/${vid}/image`, { method: "POST", body: fd, credentials: "same-origin" });
  if (!res.ok) {
    alert("Kunne ikke uploade billede.");
    return;
  }
  await refreshAll();
};

function renderDevices() {
  if (!state) return;
  const vList = document.getElementById("vehicles-list");
  vList.innerHTML = Object.values(state.vehicles || {}).map((v) => `
    <div class="list-item" style="flex-wrap:wrap;gap:8px">
      <div><strong>${escapeHtml(v.name)}</strong> <span class="pill">${escapeHtml(v.chemistry.toUpperCase())}</span> ${v.api_driver && v.api_driver !== "manual" ? `<span class="badge-native">${escapeHtml(v.api_driver)}</span>` : ""}<div class="muted small">${fmtNum(v.capacity_kwh, 1)} kWh · batteri ${Math.round(v.soc || 0)} % ${v.range_km ? "· " + Math.round(v.range_km) + " km" : ""} ${v.rfid_tag ? "· ladebrik " + escapeHtml(v.rfid_tag) : ""}</div></div>
      <div style="display:flex;gap:6px;flex-wrap:wrap">
        ${currentUser.role === "admin" ? `<button class="btn ghost small" onclick="openEditVehicle('${v.id}')">✏️ Redigér model</button>` : ""}
        ${v.api_driver && v.api_driver !== "manual" ? `<button class="btn ghost small" onclick="syncVehicle('${v.id}', false)">🔄 Sync</button>` : ""}
        ${currentUser.role === "admin" ? `<button class="btn danger small" onclick="delVehicle('${v.id}')">Slet</button>` : ""}
      </div>
      <div id="edit-veh-${v.id}" class="wizard-box hidden" style="width:100%;margin-top:6px"></div>
    </div>
  `).join("");

  const cList = document.getElementById("chargers-list");
  cList.innerHTML = Object.values(state.chargers || {}).map((c) => `
    <div class="list-item">
      <div><strong>${escapeHtml(c.name)}</strong> <span class="pill">${escapeHtml(driverLabel(c.driver))}</span><div class="muted small">Maks ${c.max_current} A · ${c.phases} faser · Sikring ${c.main_fuse_a} A · ${chargerStateLabel(c.state)}</div></div>
      ${c.driver === "zaptec" ? `<a class="btn ghost small" href="zaptec?c=${encodeURIComponent(c.id)}">⚡ Zaptec</a>` : ""}
      ${currentUser.role === "admin" ? `<button class="btn danger small" onclick="delCharger('${c.id}')">Slet</button>` : ""}
    </div>
  `).join("");
}

window.delVehicle = async (id) => { await api(`/api/vehicles/${id}`, { method: "DELETE" }); await refreshAll(); };

window.openEditVehicle = async (vid) => {
  const box = document.getElementById(`edit-veh-${vid}`);
  const v = state?.vehicles?.[vid];
  if (!box || !v) return;
  if (!box.classList.contains("hidden")) { box.classList.add("hidden"); return; }
  const models = await api("/api/catalog/ev-models");
  box.innerHTML = `
    <div class="card-head">
      <strong>✏️ Redigér bilmodel &amp; batterikemi for ${escapeHtml(v.name)}</strong>
      <button type="button" class="btn ghost small" onclick="document.getElementById('edit-veh-${vid}').classList.add('hidden')">Luk</button>
    </div>
    <div class="wizard-grid mt-sm">
      <label>Bilnavn<input id="ev-name-${vid}" value="${escapeHtml(v.name)}" /></label>
      <label>Vælg nøjagtig model fra kartotek (120 modeller)
        <select id="ev-model-${vid}" onchange="applyEditModelPreset('${vid}', this.value)">
          <option value="">-- Behold / brugerdefineret --</option>
          ${models.map((m) => `<option value="${m.id}" data-kwh="${m.battery_kwh}" data-chem="${m.chemistry.toLowerCase()}" ${v.model_key === m.id ? "selected" : ""}>${m.brand} ${m.model} (${m.battery_kwh} kWh · ${m.chemistry})</option>`).join("")}
        </select>
      </label>
      <label>Batterikapacitet (kWh)<input id="ev-kwh-${vid}" type="number" step="0.5" value="${v.capacity_kwh}" /></label>
      <label>Batterikemi
        <select id="ev-chem-${vid}">
          <option value="nmc" ${v.chemistry === "nmc" ? "selected" : ""}>NMC / NCM (80% hverdag + top-off)</option>
          <option value="lfp" ${v.chemistry === "lfp" ? "selected" : ""}>LFP (100% + ugentlig kalibrering)</option>
          <option value="nca" ${v.chemistry === "nca" ? "selected" : ""}>NCA (80% hverdag + top-off)</option>
        </select>
      </label>
    </div>
    <div class="form-row mt-sm">
      <button type="button" class="btn primary small" onclick="saveEditVehicle('${vid}')">💾 Gem ændringer</button>
    </div>
  `;
  box.classList.remove("hidden");
};

window.applyEditModelPreset = (vid, modelId) => {
  const sel = document.getElementById(`ev-model-${vid}`);
  const opt = sel?.selectedOptions?.[0];
  if (!opt || !opt.dataset.kwh) return;
  document.getElementById(`ev-kwh-${vid}`).value = opt.dataset.kwh;
  document.getElementById(`ev-chem-${vid}`).value = opt.dataset.chem || "nmc";
};

window.saveEditVehicle = async (vid) => {
  const chem = document.getElementById(`ev-chem-${vid}`).value;
  const modelKey = document.getElementById(`ev-model-${vid}`).value;
  const patch = {
    name: document.getElementById(`ev-name-${vid}`).value.trim(),
    capacity_kwh: Number(document.getElementById(`ev-kwh-${vid}`).value || 60),
    chemistry: chem,
    nmc_top_up: chem !== "lfp",
    lfp_calibration_days: chem === "lfp" ? 7 : 0,
  };
  if (modelKey) patch.model_key = modelKey;
  await api(`/api/vehicles/${vid}`, { method: "PATCH", body: JSON.stringify(patch) });
  await refreshAll();
};
window.delCharger = async (id) => { await api(`/api/chargers/${id}`, { method: "DELETE" }); await refreshAll(); };

let cachedSessions = [];
let cachedTrips = [];
let cachedHistSummary = null;
let histChartMode = "kwh";

const DRY_RUN_CONFIRM_MSG = "⚠️ ADVARSEL: Hvis du slår Prøvekørsel til, BLIVER BILEN IKKE LADET automatisk!\n\nEV Ledger simulerer kun ladeplaner og sender ingen start-, stop- eller ampere-kommandoer til ladeboksen.\n\nEr du sikker på, at du vil slå Dry-Run til?";

document.getElementById("s-dry-run")?.addEventListener("change", (e) => {
  if (e.target.checked && !confirm(DRY_RUN_CONFIRM_MSG)) {
    e.target.checked = false;
  }
});

window.toggleDryRun = async function (on) {
  if (on && !confirm(DRY_RUN_CONFIRM_MSG)) return;
  await api("/api/settings", { method: "PUT", body: JSON.stringify({ dry_run: on ? "true" : "false" }) });
  await refreshAll();
};

async function loadRefundReport(month = "") {
  const body = document.getElementById("refund-report-body");
  const sel = document.getElementById("refund-month-sel");
  if (!body) return;
  try {
    const q = month ? `?month=${encodeURIComponent(month)}` : "";
    const rep = await api(`/api/reports/monthly${q}`);
    if (sel) {
      sel.innerHTML = (rep.available_months || [rep.month]).map((m) => `<option value="${m}" ${m === rep.month ? "selected" : ""}>${m}</option>`).join("");
      sel.onchange = () => loadRefundReport(sel.value);
    }
    const pBtn = document.getElementById("btn-refund-print");
    const cBtn = document.getElementById("btn-refund-csv");
    if (pBtn) pBtn.href = `${BASE_PATH}/api/reports/monthly/print?month=${encodeURIComponent(rep.month)}`;
    if (cBtn) cBtn.href = `${BASE_PATH}/api/reports/monthly.csv?month=${encodeURIComponent(rep.month)}`;
    const rows = (rep.groups || []).map((g) => `
      <tr>
        <td><strong>${escapeHtml(g.vehicle_name)}</strong></td>
        <td>${escapeHtml(g.kind)}</td>
        <td>${escapeHtml(g.rfid_tag || "–")}</td>
        <td>${g.sessions}</td>
        <td>${g.kwh.toFixed(1).replace(".", ",")} kWh</td>
        <td>${g.grid_kwh.toFixed(1).replace(".", ",")} kWh</td>
        <td>${g.cost_kr.toFixed(2).replace(".", ",")} kr</td>
        <td style="color:var(--tx-4ade80);font-weight:700">-${g.refund_kr.toFixed(2).replace(".", ",")} kr</td>
        <td><strong>${g.net_cost_kr.toFixed(2).replace(".", ",")} kr</strong></td>
      </tr>
    `).join("") || `<tr><td colspan="9" class="muted">Ingen opladninger i ${escapeHtml(fmtMonthDa(rep.month))}.</td></tr>`;
    const offBanner = !rep.refund_enabled
      ? `<div style="margin-bottom:10px;padding:9px 12px;border-radius:10px;background:rgba(148,163,184,.12);border:1px solid rgba(148,163,184,.28);font-size:12.5px;color:var(--tx-cbd5e1)">ℹ️ <strong>Dansk elrefusion er slået fra</strong> (forventes først tilbage i 2028). Du kan stadig se månedlig afregning pr. bil/RFID og slå refusion til igen under <em>Indstillinger → Styring</em>.</div>`
      : "";
    body.innerHTML = `
      ${offBanner}
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:10px;margin-bottom:12px">
        <div class="dep-card"><div class="muted small">Total opladet</div><strong style="font-size:18px">${rep.total_kwh.toFixed(1).replace(".", ",")} kWh</strong></div>
        <div class="dep-card"><div class="muted small">Elnet (refusionsberettiget)</div><strong style="font-size:18px;color:var(--tx-38bdf8)">${rep.total_grid_kwh.toFixed(1).replace(".", ",")} kWh</strong></div>
        <div class="dep-card"><div class="muted small">${rep.refund_enabled ? `Elrefusion (${rep.refund_rate_kr.toFixed(2).replace(".", ",")} kr/kWh)` : "Elrefusion (slået fra)"}</div><strong style="font-size:18px;color:${rep.refund_enabled ? "var(--tx-4ade80)" : "var(--tx-94a3b8)"}">${rep.total_refund_kr > 0.004 ? "−" : ""}${fmtNum(rep.total_refund_kr, 2)} kr</strong></div>
        <div class="dep-card"><div class="muted small">Netto udgift</div><strong style="font-size:18px">${rep.net_cost_kr.toFixed(2).replace(".", ",")} kr</strong></div>
      </div>
      <div class="table-wrap"><table><thead><tr><th>Bil</th><th>Type</th><th>RFID</th><th>Ladninger</th><th>Total kWh</th><th>Elnet kWh</th><th>Brutto</th><th>Elrefusion</th><th>Netto</th></tr></thead><tbody>${rows}</tbody></table></div>
    `;
  } catch (e) {
    body.textContent = `Kunne ikke hente afregningsrapport: ${e.message}`;
  }
}

function buildBizQueryParams() {
  const mo = document.getElementById("biz-month-sel")?.value || "";
  const cut = document.getElementById("biz-cutoff-sel")?.value || "0";
  const qs = new URLSearchParams();
  if (cut === "custom") {
    const f = document.getElementById("biz-from-date")?.value || "";
    const t = document.getElementById("biz-to-date")?.value || "";
    if (f) qs.set("from_date", f);
    if (t) qs.set("to_date", t);
  } else {
    if (mo) qs.set("month", mo);
    qs.set("cutoff_day", cut);
  }
  return qs.toString();
}

async function loadBusinessReport(keepSel = true) {
  const body = document.getElementById("biz-report-body");
  const moSel = document.getElementById("biz-month-sel");
  const cutSel = document.getElementById("biz-cutoff-sel");
  if (!body) return;
  try {
    const cutVal = cutSel?.value || "0";
    document.getElementById("biz-from-wrap")?.classList.toggle("hidden", cutVal !== "custom");
    document.getElementById("biz-to-wrap")?.classList.toggle("hidden", cutVal !== "custom");
    const q = keepSel ? buildBizQueryParams() : "";
    const rep = await api(`/api/reports/business${q ? `?${q}` : ""}`);
    if (moSel && (!keepSel || !moSel.options.length)) {
      moSel.innerHTML = (rep.available_months || [rep.month]).map((m) => `<option value="${m}" ${m === rep.month ? "selected" : ""}>${m}</option>`).join("");
    }
    if (cutSel && !keepSel) {
      const defCut = String(rep.cutoff_day || 0);
      if ([...cutSel.options].some((o) => o.value === defCut)) cutSel.value = defCut;
    }
    const qAfter = buildBizQueryParams();
    const printBtn = document.getElementById("btn-biz-print");
    const csvBtn = document.getElementById("btn-biz-csv");
    if (printBtn) printBtn.href = `api/reports/business/print${qAfter ? `?${qAfter}` : ""}`;
    if (csvBtn) csvBtn.href = `api/reports/business.csv${qAfter ? `?${qAfter}` : ""}`;
    const badge = document.getElementById("biz-period-badge");
    if (badge) badge.textContent = `Rapportperiode: ${fmtDateDa(rep.period_from)} – ${fmtDateDa(rep.period_to)}`;

    const tot = rep.totals || { trips: 0, km: 0, reimbursement_kr: 0, cost_kr: 0, net_kr: 0 };
    const fmt = (n) => fmtNum(Number(n || 0), 2);
    const yrRows = (rep.by_year || []).map((y) => `
      <tr>
        <td><strong>${y.year}</strong></td>
        <td>${y.trips}</td>
        <td>${Number(y.km).toFixed(1).replace(".", ",")} km</td>
        <td style="color:var(--tx-4ade80);font-weight:700">+${fmt(y.reimbursement_kr)} kr</td>
        <td style="color:var(--tx-f87171)">-${fmt(y.cost_kr)} kr</td>
        <td><strong>${fmt(y.net_kr)} kr</strong></td>
      </tr>
    `).join("") || `<tr><td colspan="6" class="muted">Ingen firmakørsel registreret endnu.</td></tr>`;

    const moRows = (rep.by_month || []).map((m) => `
      <tr>
        <td><strong>${m.ym}</strong></td>
        <td>${m.trips}</td>
        <td>${Number(m.km).toFixed(1).replace(".", ",")} km</td>
        <td style="color:var(--tx-4ade80);font-weight:700">+${fmt(m.reimbursement_kr)} kr</td>
        <td style="color:var(--tx-f87171)">${Number(m.cost_kr) > 0.004 ? "−" : ""}${fmt(m.cost_kr)} kr</td>
        <td><strong>${fmt(m.net_kr)} kr</strong></td>
      </tr>
    `).join("") || `<tr><td colspan="6" class="muted">Ingen månedlige data endnu.</td></tr>`;

    const tripRows = (rep.trips || []).map((t) => `
      <tr>
        <td>${new Date(t.started_at).toLocaleString("da-DK")}</td>
        <td>${escapeHtml(t.vehicle_name || "Elbil")}</td>
        <td>${t.employer || "–"}</td>
        <td>${t.business_purpose || "–"}</td>
        <td><strong>${Number(t.distance_km).toFixed(1).replace(".", ",")} km</strong></td>
        <td>${fmt(t.reimbursement_rate_kr)} kr/km</td>
        <td style="color:var(--tx-f87171)">-${fmt(t.trip_cost_kr)} kr</td>
        <td style="color:var(--tx-4ade80);font-weight:700">+${fmt(t.reimbursement_kr)} kr</td>
        <td><strong>${fmt(t.net_kr)} kr</strong></td>
        <td><button type="button" class="btn ghost small" onclick="openBizModal('${t.id}')">✏️</button></td>
      </tr>
    `).join("") || `<tr><td colspan="10" class="muted">Ingen firmature i perioden ${rep.period_from} – ${rep.period_to}.</td></tr>`;

    body.innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:14px">
        <div class="dep-card"><div class="muted small">Firmature i periode</div><strong style="font-size:18px">${tot.trips} (${Number(tot.km).toFixed(1).replace(".", ",")} km)</strong></div>
        <div class="dep-card"><div class="muted small">Fået retur fra arbejdsgiver</div><strong style="font-size:18px;color:var(--tx-4ade80)">+${fmt(tot.reimbursement_kr)} kr</strong></div>
        <div class="dep-card"><div class="muted small">Strømudgift (kørsel)</div><strong style="font-size:18px;color:var(--tx-f87171)">${Number(tot.cost_kr) > 0.004 ? "−" : ""}${fmt(tot.cost_kr)} kr</strong></div>
        <div class="dep-card"><div class="muted small">Netto overskud</div><strong style="font-size:18px;color:var(--tx-38bdf8)">${fmt(tot.net_kr)} kr</strong></div>
      </div>
      <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr));gap:14px;margin-bottom:16px">
        <div>
          <h3 style="margin:0 0 8px;font-size:14px">📅 År for år (Firmakørsel)</h3>
          <div class="table-wrap"><table><thead><tr><th>År</th><th>Ture</th><th>Km</th><th>Retur</th><th>Strøm</th><th>Netto</th></tr></thead><tbody>${yrRows}</tbody></table></div>
        </div>
        <div>
          <h3 style="margin:0 0 8px;font-size:14px">📆 Måned for måned (Firmakørsel)</h3>
          <div class="table-wrap" style="max-height:260px;overflow-y:auto"><table><thead><tr><th>Måned</th><th>Ture</th><th>Km</th><th>Retur</th><th>Strøm</th><th>Netto</th></tr></thead><tbody>${moRows}</tbody></table></div>
        </div>
      </div>
      <h3 style="margin:0 0 8px;font-size:14px">🧾 Firmature i valgte periode (${fmtDateDa(rep.period_from)} – ${fmtDateDa(rep.period_to)})</h3>
      <div class="table-wrap"><table><thead><tr><th>Dato</th><th>Bil</th><th>Arbejdsgiver</th><th>Formål</th><th>Km</th><th>Sats</th><th>Strøm</th><th>Retur</th><th>Netto</th><th></th></tr></thead><tbody>${tripRows}</tbody></table></div>
    `;
  } catch (e) {
    body.textContent = `Kunne ikke hente firmakørsel: ${e.message}`;
  }
}

["biz-month-sel", "biz-cutoff-sel", "biz-from-date", "biz-to-date"].forEach((id) => {
  const el = document.getElementById(id);
  if (el) el.onchange = () => loadBusinessReport(true);
});

function openBizModal(tripId = "", defaultBiz = true) {
  const modal = document.getElementById("biz-trip-modal");
  if (!modal) return;
  const vSel = document.getElementById("bm-vehicle");
  const vehicles = state?.vehicles || [];
  if (vSel) {
    vSel.innerHTML = vehicles.map((v) => `<option value="${v.id}">${escapeHtml(v.name)}</option>`).join("") || `<option value="">Elbil</option>`;
  }
  const defRate = Number(state?.settings?.business_rate_kr || 3.81);
  const t = tripId ? (histCache.trips || []).find((x) => x.id === tripId) : null;
  document.getElementById("biz-modal-title").textContent = t ? "✏️ Redigér køretur" : (defaultBiz ? "💼 Tilføj firmakørsel" : "🛣️ Tilføj manuel køretur");
  document.getElementById("bm-id").value = t ? t.id : "";
  document.getElementById("bm-is-biz").checked = t ? Boolean(t.is_business) : Boolean(defaultBiz);
  if (t && t.vehicle_id && vSel) vSel.value = t.vehicle_id;
  const dtStr = t?.started_at ? new Date(t.started_at).toISOString().slice(0, 16) : new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  document.getElementById("bm-date").value = dtStr;
  document.getElementById("bm-km").value = t ? Number(t.distance_km || 0) : "";
  document.getElementById("bm-rate").value = t?.reimbursement_rate_kr != null ? t.reimbursement_rate_kr : defRate;
  document.getElementById("bm-ret").value = t?.reimbursement_kr != null ? t.reimbursement_kr : "";
  document.getElementById("bm-cost").value = t?.trip_cost_kr != null ? t.trip_cost_kr : "";
  document.getElementById("bm-employer").value = t?.employer || "";
  document.getElementById("bm-purpose").value = t?.business_purpose || "";
  document.getElementById("bm-start").value = t?.start_label || "";
  document.getElementById("bm-end").value = t?.end_label || "";
  document.getElementById("bm-note").value = t?.note || "";
  document.getElementById("bm-delete-btn")?.classList.toggle("hidden", !t);
  if (t && t.reimbursement_kr == null) recalcBizModal();
  modal.classList.remove("hidden");
}

function closeBizModal() {
  document.getElementById("biz-trip-modal")?.classList.add("hidden");
}

function recalcBizModal() {
  const km = Number(document.getElementById("bm-km")?.value || 0);
  const rate = Number(document.getElementById("bm-rate")?.value || 0);
  const retEl = document.getElementById("bm-ret");
  if (retEl && km > 0 && rate > 0) retEl.value = (km * rate).toFixed(2);
}

async function deleteBizModalTrip() {
  const id = document.getElementById("bm-id")?.value;
  if (!id || !confirm("Vil du slette denne tur?")) return;
  await api(`/api/trips/${id}`, { method: "DELETE" });
  closeBizModal();
  await loadHistory();
  if (!document.getElementById("history-pane-business")?.classList.contains("hidden")) loadBusinessReport(true);
}

document.getElementById("biz-modal-form")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = document.getElementById("bm-id").value;
  const vSel = document.getElementById("bm-vehicle");
  const payload = {
    is_business: document.getElementById("bm-is-biz").checked,
    vehicle_id: vSel?.value || null,
    vehicle_name: vSel?.selectedOptions?.[0]?.text || "Elbil",
    started_at: new Date(document.getElementById("bm-date").value).toISOString(),
    distance_km: Number(document.getElementById("bm-km").value || 0),
    reimbursement_rate_kr: document.getElementById("bm-rate").value !== "" ? Number(document.getElementById("bm-rate").value) : null,
    reimbursement_kr: document.getElementById("bm-ret").value !== "" ? Number(document.getElementById("bm-ret").value) : null,
    trip_cost_kr: document.getElementById("bm-cost").value !== "" ? Number(document.getElementById("bm-cost").value) : null,
    employer: document.getElementById("bm-employer").value.trim(),
    business_purpose: document.getElementById("bm-purpose").value.trim(),
    start_label: document.getElementById("bm-start").value.trim(),
    end_label: document.getElementById("bm-end").value.trim(),
    note: document.getElementById("bm-note").value.trim(),
  };
  if (id) {
    await api(`/api/trips/${id}`, { method: "PATCH", body: JSON.stringify(payload) });
  } else {
    await api("/api/trips", { method: "POST", body: JSON.stringify(payload) });
  }
  closeBizModal();
  await loadHistory();
  if (!document.getElementById("history-pane-business")?.classList.contains("hidden")) loadBusinessReport(true);
});

document.querySelectorAll("#history-subnav .subtab").forEach((btn) => {
  btn.onclick = () => {
    const sub = btn.dataset.hsub;
    document.querySelectorAll("#history-subnav .subtab").forEach((b) => b.classList.toggle("active", b === btn));
    document.getElementById("history-pane-charges").classList.toggle("hidden", sub !== "charges");
    document.getElementById("history-pane-trips").classList.toggle("hidden", sub !== "trips");
    document.getElementById("history-pane-business")?.classList.toggle("hidden", sub !== "business");
    document.getElementById("history-pane-refund")?.classList.toggle("hidden", sub !== "refund");
    if (sub === "refund") loadRefundReport();
    if (sub === "business") loadBusinessReport(false);
  };
});

document.querySelectorAll("#hist-chart-mode button").forEach((btn) => {
  btn.onclick = () => {
    histChartMode = btn.dataset.hmode || "kwh";
    document.querySelectorAll("#hist-chart-mode button").forEach((b) => b.classList.toggle("active", b === btn));
    renderHistoryView();
  };
});

["hist-year", "hist-month", "hist-kind"].forEach((id) => {
  const el = document.getElementById(id);
  if (el) el.onchange = () => renderHistoryView();
});

async function loadSessions() {
  const [rows, trips, sum] = await Promise.all([
    api("/api/sessions?limit=2000"),
    api("/api/trips?limit=2000"),
    api("/api/history/summary"),
  ]);
  cachedSessions = rows || [];
  cachedTrips = trips || [];
  cachedHistSummary = sum;

  // Populate years dynamically from sessions + trips
  const years = new Set();
  cachedSessions.forEach((r) => { if (r.started_at) years.add(String(r.started_at).slice(0, 4)); });
  cachedTrips.forEach((t) => { if (t.started_at) years.add(String(t.started_at).slice(0, 4)); });
  const sortedYears = [...years].filter((y) => /^\d{4}$/.test(y)).sort().reverse();
  const ySel = document.getElementById("hist-year");
  if (ySel) {
    const prev = ySel.value;
    ySel.innerHTML = `<option value="all">Alle år</option>` + sortedYears.map((y) => `<option value="${y}">${y}</option>`).join("");
    if (prev && (prev === "all" || sortedYears.includes(prev))) {
      ySel.value = prev;
    } else if (sortedYears.length) {
      ySel.value = sortedYears[0]; // default to newest year for clean monthly breakdown
    }
  }
  renderHistoryView();
  const consBtn = document.getElementById("btn-consolidate-sessions");
  if (consBtn && !consBtn.dataset.bound) {
    consBtn.dataset.bound = "1";
    consBtn.addEventListener("click", async () => {
      consBtn.disabled = true;
      const msgEl = document.getElementById("consolidate-msg");
      try {
        const res = await api("/api/sessions/consolidate", { method: "POST" });
        if (msgEl) {
          msgEl.classList.remove("hidden");
          msgEl.textContent = `✅ Sessioner gennemgået: ${res.before} → ${res.after} samlede (${res.merged} lagt sammen, ${res.dropped} tomme fjernet).`;
        }
        await loadHistory();
      } catch (e) {
        if (msgEl) {
          msgEl.classList.remove("hidden");
          msgEl.textContent = `❌ Kunne ikke samle sessioner: ${e.message}`;
        }
      } finally {
        consBtn.disabled = false;
      }
    });
  }
}

function renderHistoryView() {
  const yr = document.getElementById("hist-year")?.value || "all";
  const mo = document.getElementById("hist-month")?.value || "all";
  const kind = document.getElementById("hist-kind")?.value || "all";
  const MONTHS_DA = ["Jan", "Feb", "Mar", "Apr", "Maj", "Jun", "Jul", "Aug", "Sep", "Okt", "Nov", "Dec"];

  const matchDate = (iso) => {
    const s = String(iso || "");
    if (yr !== "all" && !s.startsWith(yr)) return false;
    if (mo !== "all" && s.slice(5, 7) !== mo) return false;
    return true;
  };

  const fSessions = cachedSessions.filter((r) => matchDate(r.started_at) && (kind === "all" || r.kind === kind));
  const fTrips = cachedTrips.filter((t) => matchDate(t.started_at));

  const totKwh = fSessions.reduce((a, r) => a + Number(r.kwh || 0), 0);
  const totCost = fSessions.reduce((a, r) => a + Number(r.cost || 0), 0);
  const avgKr = totKwh > 0 ? totCost / totKwh : 0;
  const totKm = fTrips.reduce((a, t) => a + Number(t.distance_km || 0), 0);
  const odo = fTrips.length ? Math.max(...fTrips.map((t) => Number(t.end_odometer_km || 0))) : (cachedHistSummary?.odometer_km || 0);
  const krPerKm = totKm > 10 && totCost > 0 ? `${(totCost / totKm).toFixed(2).replace(".", ",")} kr/km` : "–";

  const lbl = document.getElementById("hist-period-label");
  if (lbl) {
    const pTxt = yr === "all" ? "Alle år" : (mo === "all" ? `Hele ${yr}` : `${MONTHS_DA[Number(mo) - 1]} ${yr}`);
    lbl.textContent = `${pTxt} · ${fSessions.length} ${fSessions.length === 1 ? "ladning" : "ladninger"} · ${fTrips.length} ${fTrips.length === 1 ? "tur" : "ture"}`;
  }

  document.getElementById("hist-kwh").textContent = `${totKwh.toLocaleString("da-DK", { maximumFractionDigits: 1 })} kWh`;
  document.getElementById("hist-sessions").textContent = `${fSessions.length} ${fSessions.length === 1 ? "ladesession" : "ladesessioner"}`;
  document.getElementById("hist-cost").textContent = `${totCost.toLocaleString("da-DK", { maximumFractionDigits: 0 })} kr`;
  document.getElementById("hist-avg").textContent = `Gns.: ${avgKr.toFixed(2).replace(".", ",")} kr/kWh`;
  document.getElementById("hist-km").textContent = `${totKm.toLocaleString("da-DK", { maximumFractionDigits: 0 })} km`;
  document.getElementById("hist-trips").textContent = `${fTrips.length} ${fTrips.length === 1 ? "køretur" : "køreture"}`;
  document.getElementById("hist-odo").textContent = odo ? `${Math.round(odo).toLocaleString("da-DK")} km` : "–";
  const whEl = document.getElementById("hist-whkm");
  if (whEl) whEl.textContent = totKm > 10 ? `Energiudgift: ${krPerKm}` : "Km-tæller";

  renderHistoryChart(fSessions, fTrips, yr, mo, MONTHS_DA);

  const kindLabels = { home: "Hjemme", guest: "Gæst", supercharger: "Supercharger", public: "Ude", away: "Ude" };
  const fmtHm = (iso) => iso ? new Date(iso).toLocaleTimeString("da-DK", { hour: "2-digit", minute: "2-digit" }) : "";
  const fmtDay = (iso) => iso ? new Date(iso).toLocaleDateString("da-DK", { day: "numeric", month: "short" }) : "";
  const fmtFull = (iso) => iso ? new Date(iso).toLocaleString("da-DK", { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "Aktiv nu";
  const fmtDur = (sIso, eIso) => {
    if (!sIso || !eIso) return "";
    const mins = Math.max(0, Math.round((new Date(eIso) - new Date(sIso)) / 60000));
    if (mins < 1) return "";
    const h = Math.floor(mins / 60), m = mins % 60;
    return h > 0 ? `${h}t ${m}m` : `${m}m`;
  };
  window._expandedSessionIds = window._expandedSessionIds || new Set();
  window._sessPage = window._sessPage || 1;
  const SESS_PER_PAGE = 12;

  const qSearch = (document.getElementById("sess-search")?.value || "").trim().toLowerCase();
  const qFrom = document.getElementById("sess-from")?.value || "";
  const qTo = document.getElementById("sess-to")?.value || "";
  const clearBtn = document.getElementById("sess-clear");
  if (clearBtn) clearBtn.classList.toggle("hidden", !qSearch && !qFrom && !qTo);

  const filteredSessions = fSessions.filter((r) => {
    const localDay = r.started_at ? new Date(r.started_at).toLocaleDateString("sv-SE") : "";
    if (qFrom && (!localDay || localDay < qFrom)) return false;
    if (qTo && (!localDay || localDay > qTo)) return false;
    if (qSearch) {
      const place = r.location_name || r.operator || r.charger_name || "";
      const dayTxt = fmtDay(r.started_at);
      const hay = `${localDay} ${dayTxt} ${r.vehicle_name || ""} ${place} ${kindLabels[r.kind] || r.kind || ""}`.toLowerCase();
      if (!hay.includes(qSearch)) return false;
    }
    return true;
  });

  const totalPages = Math.max(1, Math.ceil(filteredSessions.length / SESS_PER_PAGE));
  if (window._sessPage > totalPages) window._sessPage = totalPages;
  if (window._sessPage < 1) window._sessPage = 1;
  const startIdx = (window._sessPage - 1) * SESS_PER_PAGE;
  const pageSessions = filteredSessions.slice(startIdx, startIdx + SESS_PER_PAGE);

  const pager = document.getElementById("sessions-pager");
  const prevBtn = document.getElementById("sess-prev");
  const nextBtn = document.getElementById("sess-next");
  const pageInfo = document.getElementById("sess-page-info");
  if (pager) {
    pager.classList.toggle("hidden", filteredSessions.length <= SESS_PER_PAGE);
    if (pageInfo) pageInfo.textContent = `Side ${window._sessPage} af ${totalPages} (${filteredSessions.length} sessioner)`;
    if (prevBtn) prevBtn.disabled = window._sessPage <= 1;
    if (nextBtn) nextBtn.disabled = window._sessPage >= totalPages;
  }

  ["sess-search", "sess-from", "sess-to"].forEach((id) => {
    const el = document.getElementById(id);
    if (el && !el.dataset.bound) {
      el.dataset.bound = "1";
      el.addEventListener("input", () => { window._sessPage = 1; renderHistoryView(); });
    }
  });
  if (clearBtn && !clearBtn.dataset.bound) {
    clearBtn.dataset.bound = "1";
    clearBtn.addEventListener("click", () => {
      const s = document.getElementById("sess-search"); if (s) s.value = "";
      const f = document.getElementById("sess-from"); if (f) f.value = "";
      const t = document.getElementById("sess-to"); if (t) t.value = "";
      window._sessPage = 1;
      renderHistoryView();
    });
  }
  if (prevBtn && !prevBtn.dataset.bound) {
    prevBtn.dataset.bound = "1";
    prevBtn.addEventListener("click", () => { if (window._sessPage > 1) { window._sessPage -= 1; renderHistoryView(); } });
  }
  if (nextBtn && !nextBtn.dataset.bound) {
    nextBtn.dataset.bound = "1";
    nextBtn.addEventListener("click", () => { window._sessPage += 1; renderHistoryView(); });
  }

  const sessBody = document.getElementById("sessions-body");
  sessBody.innerHTML = pageSessions.length ? pageSessions.map((r) => {
    const sid = String(r.id || r.started_at || "");
    const isOpen = window._expandedSessionIds.has(sid);
    const socTxt = (r.start_soc != null && r.end_soc != null) ? `${Math.round(r.start_soc)}% → ${Math.round(r.end_soc)}%` : "–";
    const krNum = Number(r.cost || 0);
    const kwhNum = Number(r.kwh || 0);
    const krPerKwh = kwhNum > 0.05 ? `${(krNum / kwhNum).toFixed(2).replace(".", ",")} kr/kWh` : "–";
    const place = r.location_name || r.operator || r.charger_name || "–";
    const kLbl = kindLabels[r.kind] || r.kind || "Hjemme";
    const dur = fmtDur(r.started_at, r.ended_at);
    const timeSpan = r.ended_at ? `${fmtHm(r.started_at)} – ${fmtHm(r.ended_at)}` : `${fmtHm(r.started_at)} → nu`;
    const solarPct = Number(r.solar_share_pct || 0);
    const solarKwh = kwhNum * (solarPct / 100);
    const gridKwh = Math.max(0, kwhNum - solarKwh);
    const solarTxt = solarPct > 1 ? ` · ☀️ ${Math.round(solarPct)}%` : "";
    const cur = escapeHtml(r.currency || "kr");
    return `
      <tr class="ledger-row${isOpen ? " is-open" : ""}" data-sid="${escapeHtml(sid)}">
        <td class="lc-time">
          <div class="lc-main"><span class="lc-chev">▸</span> ${fmtDay(r.started_at)} · ${timeSpan}</div>
          <div class="lc-sub">${dur || "Aktiv"}${solarTxt}</div>
        </td>
        <td class="lc-place">
          <div class="lc-main">${escapeHtml(r.vehicle_name || "Elbil")} <span class="pill lc-pill">${escapeHtml(kLbl)}</span></div>
          <div class="lc-sub">${escapeHtml(place)}</div>
        </td>
        <td class="lc-soc">${socTxt}</td>
        <td class="lc-kwh"><strong>${kwhNum.toFixed(2).replace(".", ",")}</strong> <span class="muted">kWh</span></td>
        <td class="lc-cost">
          <div class="lc-price">${krNum.toFixed(2).replace(".", ",")} ${cur}</div>
          <div class="lc-sub">${krPerKwh}</div>
        </td>
      </tr>
      <tr class="ledger-detail-row${isOpen ? "" : " hidden"}" data-detail-for="${escapeHtml(sid)}">
        <td colspan="5">
          <div class="ledger-detail-card">
            <div class="ld-item"><span>Start</span><strong>${fmtFull(r.started_at)}</strong></div>
            <div class="ld-item"><span>Slut</span><strong>${fmtFull(r.ended_at)}</strong></div>
            <div class="ld-item"><span>Varighed</span><strong>${dur || "I gang"}</strong></div>
            <div class="ld-item"><span>Batteri</span><strong>${socTxt}</strong></div>
            <div class="ld-item"><span>Elnet / Solstrøm</span><strong>${gridKwh.toFixed(2).replace(".", ",")} kWh · ☀️ ${solarKwh.toFixed(2).replace(".", ",")} kWh (${Math.round(solarPct)}%)</strong></div>
            <div class="ld-item"><span>Gennemsnitspris</span><strong>${krPerKwh}</strong></div>
            ${r.avg_co2_g != null ? `<div class="ld-item"><span>CO₂-aftryk</span><strong>${Math.round(Number(r.avg_co2_g))} g/kWh</strong></div>` : ""}
            ${r.rfid_tag ? `<div class="ld-item"><span>RFID-brik</span><strong>${escapeHtml(r.rfid_tag)}</strong></div>` : ""}
            ${r.operator ? `<div class="ld-item"><span>Operatør</span><strong>${escapeHtml(r.operator)}</strong></div>` : ""}
            ${r.note ? `<div class="ld-item" style="grid-column:1/-1"><span>Note</span><strong>${escapeHtml(r.note)}</strong></div>` : ""}
          </div>
        </td>
      </tr>
    `;
  }).join("") : `<tr><td colspan="5" class="muted">Ingen ladesessioner i denne periode.</td></tr>`;

  if (!sessBody.dataset.clickBound) {
    sessBody.dataset.clickBound = "1";
    sessBody.addEventListener("click", (ev) => {
      const row = ev.target?.closest?.("tr.ledger-row[data-sid]");
      if (!row) return;
      const sid = row.dataset.sid;
      const det = sessBody.querySelector(`tr.ledger-detail-row[data-detail-for="${CSS.escape(sid)}"]`);
      if (!det) return;
      const open = det.classList.contains("hidden");
      det.classList.toggle("hidden", !open);
      row.classList.toggle("is-open", open);
      if (open) window._expandedSessionIds.add(sid);
      else window._expandedSessionIds.delete(sid);
    });
  }

  document.getElementById("trips-body").innerHTML = fTrips.length ? fTrips.map((t) => {
    const socTxt = (t.start_soc != null && t.end_soc != null) ? `${Math.round(t.start_soc)}% → ${Math.round(t.end_soc)}%` : "–";
    const odoTxt = t.end_odometer_km != null ? `${Math.round(t.end_odometer_km).toLocaleString("da-DK")} km` : "–";
    const tempTxt = t.outside_temp_c != null ? `${Number(t.outside_temp_c).toFixed(1).replace(".", ",")} °C` : "–";
    const bizBtn = t.is_business
      ? `<button type="button" class="btn primary small" onclick="openBizModal('${t.id}')" title="${t.business_purpose || 'Firmakørsel'}">💼 +${Number(t.reimbursement_kr || 0).toFixed(0)} kr</button>`
      : `<button type="button" class="btn ghost small" onclick="openBizModal('${t.id}')">💼 Markér</button>`;
    return `
      <tr>
        <td>${new Date(t.started_at).toLocaleString("da-DK")}</td>
        <td>${escapeHtml(t.vehicle_name || "Elbil")}</td>
        <td><strong>${Number(t.distance_km).toFixed(1).replace(".", ",")} km</strong></td>
        <td>${odoTxt}</td>
        <td>${socTxt}</td>
        <td>${tempTxt}</td>
        <td>${bizBtn}</td>
      </tr>
    `;
  }).join("") : `<tr><td colspan="7" class="muted">Ingen køreture i denne periode.</td></tr>`;
}

function renderHistoryChart(fSessions, fTrips, yr, mo, MONTHS_DA) {
  const wrap = document.getElementById("hist-chart");
  const titleEl = document.getElementById("hist-chart-title");
  if (!wrap) return;

  const isDaily = mo !== "all" && yr !== "all";
  const buckets = [];
  if (isDaily) {
    const daysInMo = new Date(Number(yr), Number(mo), 0).getDate();
    for (let d = 1; d <= daysInMo; d++) {
      const key = `${yr}-${mo}-${String(d).padStart(2, "0")}`;
      buckets.push({ key, label: `${d}.`, title: `${d}. ${MONTHS_DA[Number(mo) - 1]} ${yr}`, kwh: 0, cost: 0, km: 0, nCharges: 0, nTrips: 0 });
    }
    const byK = Object.fromEntries(buckets.map((b) => [b.key, b]));
    fSessions.forEach((r) => { const b = byK[String(r.started_at || "").slice(0, 10)]; if (b) { b.kwh += Number(r.kwh || 0); b.cost += Number(r.cost || 0); b.nCharges++; } });
    fTrips.forEach((t) => { const b = byK[String(t.started_at || "").slice(0, 10)]; if (b) { b.km += Number(t.distance_km || 0); b.nTrips++; } });
  } else if (yr !== "all") {
    for (let m = 1; m <= 12; m++) {
      const key = `${yr}-${String(m).padStart(2, "0")}`;
      buckets.push({ key, label: MONTHS_DA[m - 1], title: `${MONTHS_DA[m - 1]} ${yr}`, kwh: 0, cost: 0, km: 0, nCharges: 0, nTrips: 0 });
    }
    const byK = Object.fromEntries(buckets.map((b) => [b.key, b]));
    fSessions.forEach((r) => { const b = byK[String(r.started_at || "").slice(0, 7)]; if (b) { b.kwh += Number(r.kwh || 0); b.cost += Number(r.cost || 0); b.nCharges++; } });
    fTrips.forEach((t) => { const b = byK[String(t.started_at || "").slice(0, 7)]; if (b) { b.km += Number(t.distance_km || 0); b.nTrips++; } });
  } else {
    const map = {};
    const ensure = (ym) => {
      if (!map[ym]) {
        const [y, m] = ym.split("-");
        map[ym] = { key: ym, label: `${MONTHS_DA[Number(m) - 1]} ${y.slice(2)}`, title: `${MONTHS_DA[Number(m) - 1]} ${y}`, kwh: 0, cost: 0, km: 0, nCharges: 0, nTrips: 0 };
      }
      return map[ym];
    };
    fSessions.forEach((r) => { const ym = String(r.started_at || "").slice(0, 7); if (/^\d{4}-\d{2}$/.test(ym)) { const b = ensure(ym); b.kwh += Number(r.kwh || 0); b.cost += Number(r.cost || 0); b.nCharges++; } });
    fTrips.forEach((t) => { const ym = String(t.started_at || "").slice(0, 7); if (/^\d{4}-\d{2}$/.test(ym)) { const b = ensure(ym); b.km += Number(t.distance_km || 0); b.nTrips++; } });
    Object.keys(map).sort().forEach((k) => buckets.push(map[k]));
  }

  if (titleEl) {
    const unitName = histChartMode === "kwh" ? "Ladet energi (kWh)" : (histChartMode === "cost" ? "Ladeudgift (kr)" : "Kørte kilometer (km)");
    titleEl.textContent = `📈 ${isDaily ? "Daglig" : "Månedlig"} ${unitName}`;
  }

  if (!buckets.length) {
    wrap.innerHTML = `<div class="muted small">Ingen data til graf i denne periode.</div>`;
    return;
  }

  wrap.innerHTML = `
    <div class="chart-shell" id="hist-chart-shell">
      <canvas id="hist-canvas" class="chart-canvas-svg"></canvas>
      <div id="hist-tooltip" class="chart-tooltip hidden"></div>
    </div>
  `;

  const shell = document.getElementById("hist-chart-shell");
  const canvas = document.getElementById("hist-canvas");
  const tip = document.getElementById("hist-tooltip");
  if (!canvas || !shell) return;

  const cssW = Math.max(320, shell.clientWidth || 760);
  const cssH = 240;
  const dpr = Math.min(window.devicePixelRatio || 1, 2);
  canvas.width = Math.round(cssW * dpr);
  canvas.height = Math.round(cssH * dpr);
  canvas.style.width = `${cssW}px`;
  canvas.style.height = `${cssH}px`;

  const vals = buckets.map((b) => b[histChartMode]);
  const maxV = Math.max(...vals, 1) * 1.15;
  const padL = 56, padR = 18, padT = 20, padB = 30;
  const plotW = cssW - padL - padR, plotH = cssH - padT - padB;
  const stepX = plotW / buckets.length;
  const barCol = histChartMode === "kwh" ? "#22c55e" : (histChartMode === "cost" ? "#38bdf8" : "#a78bfa");
  const unitLbl = histChartMode === "kwh" ? "kWh" : (histChartMode === "cost" ? "kr" : "km");

  const draw = (hov = -1) => {
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);
    ctx.font = "11px system-ui, -apple-system, sans-serif";

    [0, 0.5, 1].forEach((f) => {
      const y = padT + plotH * (1 - f);
      ctx.strokeStyle = f === 0 ? cssRgba("--rgb-255-255-255", 0.16) : cssRgba("--rgb-255-255-255", 0.06);
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(cssW - padR, y); ctx.stroke();
      ctx.fillStyle = cssVar("--tx-94a3b8");
      ctx.textAlign = "right";
      ctx.fillText(`${fmtNum(maxV * f, maxV < 10 ? 1 : 0)} ${unitLbl}`, padL - 8, y + 4);
    });

    buckets.forEach((b, i) => {
      const v = b[histChartMode];
      const x0 = padL + i * stepX;
      const gap = Math.max(2, Math.min(12, stepX * 0.24));
      const bw = Math.max(3, stepX - gap);
      const bx = x0 + gap / 2;
      const bh = v > 0 ? Math.max(4, (v / maxV) * plotH) : 0;
      const by = padT + plotH - bh;
      const isHov = i === hov;

      if (bh > 0) {
        ctx.fillStyle = barCol;
        ctx.globalAlpha = isHov ? 1.0 : 0.78;
        ctx.beginPath();
        if (ctx.roundRect) ctx.roundRect(bx, by, bw, bh, [5, 5, 2, 2]);
        else ctx.rect(bx, by, bw, bh);
        ctx.fill();
        ctx.globalAlpha = 1.0;
        if (isHov) {
          ctx.strokeStyle = cssVar("--tx-ffffff");
          ctx.lineWidth = 1.5;
          ctx.stroke();
        }
      }

      const lblStep = buckets.length > 20 ? 3 : (buckets.length > 14 ? 2 : 1);
      if (i % lblStep === 0 || i === buckets.length - 1) {
        ctx.fillStyle = isHov ? cssVar("--tx-f8fafc") : cssVar("--tx-94a3b8");
        ctx.textAlign = "center";
        ctx.fillText(b.label, x0 + stepX / 2, cssH - 10);
      }
    });
  };

  draw(-1);
  canvas.onmousemove = (ev) => {
    const rect = canvas.getBoundingClientRect();
    const mx = ev.clientX - rect.left;
    if (mx < padL || mx > cssW - padR) { tip.classList.add("hidden"); draw(-1); return; }
    const idx = Math.max(0, Math.min(buckets.length - 1, Math.floor((mx - padL) / stepX)));
    const b = buckets[idx];
    draw(idx);
    const avg = b.kwh > 0 ? (b.cost / b.kwh).toFixed(2).replace(".", ",") + " kr/kWh" : "–";
    tip.innerHTML = `
      <div class="chart-tt-time">${b.title}</div>
      <div class="chart-tt-row"><span>Ladet</span><strong style="color:var(--tx-4ade80)">${b.kwh.toFixed(1).replace(".", ",")} kWh (${b.nCharges})</strong></div>
      <div class="chart-tt-row"><span>Pris</span><strong style="color:var(--tx-38bdf8)">${b.cost.toFixed(0)} kr (${avg})</strong></div>
      <div class="chart-tt-row"><span>Kørt</span><strong style="color:var(--tx-a78bfa)">${b.km.toFixed(0)} km (${b.nTrips} ture)</strong></div>
    `;
    tip.classList.remove("hidden");
    const cx = padL + idx * stepX + stepX / 2;
    tip.style.left = `${cx + 230 > cssW ? Math.max(8, cx - 228) : cx + 14}px`;
    tip.style.top = `12px`;
  };
  canvas.onmouseleave = () => { tip.classList.add("hidden"); draw(-1); };
}

async function loadSettings() {
  if (currentUser.role !== "admin") return;
  const [s, keys, users, circuits] = await Promise.all([
    api("/api/settings"),
    api("/api/api-keys"),
    api("/api/users"),
    api("/api/circuits"),
  ]);
  document.getElementById("s-price-source").value = s.price_source || "energidataservice";
  document.getElementById("sl-postal").value = s.stromligning_postal || "";
  document.getElementById("sl-forecasts").checked = (s.stromligning_forecasts || "1") === "1";
  window._slMeta = {
    lat: s.stromligning_lat || "",
    lon: s.stromligning_lon || "",
    supplier: s.stromligning_supplier || "",
    company_id: s.stromligning_company_id || "",
    company_name: s.stromligning_company_name || "",
  };
  document.getElementById("sl-supplier-info").textContent = s.stromligning_supplier
    ? `Aktivt netselskab: ${s.stromligning_supplier} · Udbyder: ${s.stromligning_company_name || s.stromligning_company_id || "ikke valgt"}`
    : "Indtast dit postnummer og klik 'Find netselskab & udbydere'.";
  document.getElementById("s-area").value = s.price_area || "DK1";
  document.getElementById("s-vat").value = s.vat_rate || "0.25";
  document.getElementById("s-tariff").value = s.tariff_dkk || "0.90";
  document.getElementById("s-ha-url").value = s.ha_url || "";
  document.getElementById("s-ha-token").value = "";
  document.getElementById("s-phase-switch").checked = (s.phase_switch_enabled || "1") === "1";
  const fuseBox = document.getElementById("s-fuse-protection");
  if (fuseBox) fuseBox.checked = (s.fuse_protection_enabled || "0") === "1";
  const restartBox = document.getElementById("s-auto-restart");
  if (restartBox) restartBox.checked = (s.auto_restart_charger_fault || "0") === "1";
  const notifyBox = document.getElementById("s-notify-targets");
  if (notifyBox) notifyBox.value = s.notify_targets || "";
  document.getElementById("s-phase-delay").value = s.phase_switch_delay_s || "180";
  document.getElementById("s-batt-lock").checked = (s.battery_grid_lock || "1") === "1";
  document.getElementById("s-cloud-buf").value = s.solar_cloud_buffer_s || "180";
  const hasSolarOrBatt = !!(state?.site?.has_solar || state?.site?.has_battery);
  document.getElementById("s-solar-ctrl-row")?.classList.toggle("hidden", !hasSolarOrBatt);
  if (document.getElementById("s-dry-run")) document.getElementById("s-dry-run").checked = String(s.dry_run || "").toLowerCase() === "true" || s.dry_run === "1";
  if (document.getElementById("s-refund-enabled")) document.getElementById("s-refund-enabled").checked = String(s.refund_enabled || "0").toLowerCase() === "true" || s.refund_enabled === "1";
  if (document.getElementById("s-refund-rate")) document.getElementById("s-refund-rate").value = s.refund_rate_kr || "0.89";
  if (document.getElementById("s-business-rate")) document.getElementById("s-business-rate").value = s.business_rate_kr || "3.81";
  if (document.getElementById("s-business-cutoff")) document.getElementById("s-business-cutoff").value = s.business_cutoff_day || "0";
  if (document.getElementById("s-ocpp-upstream")) document.getElementById("s-ocpp-upstream").value = s.ocpp_upstream_url || "";

  document.getElementById("circuits-list").innerHTML = (circuits || []).map((c) => `
    <div class="list-item">
      <div><strong>${escapeHtml(c.name)}</strong> <span class="pill">${c.max_current_a} A</span></div>
      <button class="btn danger small" onclick="delCircuit('${c.id}')">Slet</button>
    </div>
  `).join("") || `<div class="muted small">Ingen sikringsgrupper oprettet endnu.</div>`;

  document.getElementById("apikeys-list").innerHTML = keys.map((k) => `
    <div class="list-item">
      <div><strong>${escapeHtml(k.name)}</strong> <span class="pill ${k.role === "agent" ? "blue" : ""}">${k.role === "agent" ? "agent · kun læsning" : roleLabel(k.role)}</span> <span class="muted small">(${escapeHtml(k.prefix)}…)</span></div>
      <button class="btn danger small" onclick="delKey('${k.id}')">Fjern</button>
    </div>
  `).join("") || `<div class="muted small">Ingen API-nøgler oprettet endnu.</div>`;

  document.getElementById("users-list").innerHTML = users.map((u) => `
    <div class="list-item">
      <div><strong>${escapeHtml(u.display_name || u.username)}</strong> <span class="pill">${roleLabel(u.role)}</span> ${u.rfid_tag ? `<span class="muted small">RFID: ${escapeHtml(u.rfid_tag)}</span>` : ""}</div>
      ${u.id !== currentUser.id ? `<button class="btn danger small" onclick="delUser('${u.id}')">Slet</button>` : `<span class="muted small">Dig</span>`}
    </div>
  `).join("");
}

window.delKey = async (id) => { await api(`/api/api-keys/${id}`, { method: "DELETE" }); loadSettings(); };
window.delUser = async (id) => { await api(`/api/users/${id}`, { method: "DELETE" }); loadSettings(); };
window.delCircuit = async (id) => { await api(`/api/circuits/${id}`, { method: "DELETE" }); loadSettings(); };
window.syncVehicle = async (id, wake = false) => {
  const res = await api(`/api/vehicles/${id}/sync?wake=${wake ? "true" : "false"}`, { method: "POST" });
  alert(res.ok ? `Synkroniseret! SoC: ${res.soc ?? "–"} %, Rækkevidde: ${res.range_km ?? "–"} km` : `Sync fejlede: ${res.error || "ukendt fejl"}`);
  await refreshAll();
};

function setupForms() {
  // Simulator sliders (only bound if present)
  if (document.getElementById("sim-pv")) {
    const sendSim = async () => {
      const pv = Number(document.getElementById("sim-pv").value);
      const house = Number(document.getElementById("sim-house").value);
      const batt = Number(document.getElementById("sim-batt").value);
      document.getElementById("sim-pv-val").textContent = `${pv} W`;
      document.getElementById("sim-house-val").textContent = `${house} W`;
      document.getElementById("sim-batt-val").textContent = `${batt} W`;
      await api("/api/simulator", { method: "POST", body: JSON.stringify({ pv_w: pv, house_w: house, battery_w: batt }) });
    };
    ["sim-pv", "sim-house", "sim-batt"].forEach((id) => {
      const el = document.getElementById(id);
      if (el) el.oninput = sendSim;
    });
    let simPlugged = true;
    const sp = document.getElementById("sim-plug-toggle");
    if (sp) sp.onclick = async () => {
      simPlugged = !simPlugged;
      await api("/api/simulator", { method: "POST", body: JSON.stringify({ plugged: simPlugged }) });
    };
    const sg = document.getElementById("sim-guest-rfid");
    if (sg) sg.onclick = async () => {
      await api("/api/simulator", { method: "POST", body: JSON.stringify({ rfid_tag: "GUEST-001" }) });
    };
  }

  document.getElementById("add-vehicle-form").onsubmit = async (e) => {
    e.preventDefault();
    await api("/api/vehicles", {
      method: "POST",
      body: JSON.stringify({
        name: document.getElementById("v-name").value,
        model_key: document.getElementById("v-model").value,
        rfid_tag: document.getElementById("v-rfid").value || null,
      }),
    });
    e.target.reset();
    await refreshAll();
  };

  document.getElementById("add-charger-form").onsubmit = async (e) => {
    e.preventDefault();
    const driver = document.getElementById("c-driver").value;
    const extra = document.getElementById("c-extra").value.trim();
    const config = driver === "ocpp" ? { cp_id: extra || "charger1" }
      : driver === "goe" ? { host: extra }
      : driver === "ha_bridge" ? { switch_entity: extra } : {};
    await api("/api/chargers", {
      method: "POST",
      body: JSON.stringify({
        name: document.getElementById("c-name").value,
        driver,
        max_current: Number(document.getElementById("c-max-a").value || 16),
        main_fuse_a: Number(document.getElementById("c-fuse-a").value || 25),
        config,
      }),
    });
    e.target.reset();
    await refreshAll();
  };

  let slAllCompanies = [];
  const escHtml = (v) => String(v ?? "").replace(/[&<>"']/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;", "'": "&#39;" }[ch]));
  const fmtOre = (kr) => kr == null ? "–" : `${(Number(kr) * 100).toFixed(2).replace(".", ",")} øre/kWh`;
  const fmtKrMd = (kr) => kr == null ? "–" : `${Number(kr).toFixed(2).replace(".", ",")} kr/md`;

  const renderSlPreview = (c) => {
    const box = document.getElementById("sl-preview");
    if (!box) return;
    if (!c) {
      box.innerHTML = `<div class="muted small">Hold musen over en strømudbyder til venstre for at se aftalens priser, abonnement og vilkår.</div>`;
      return;
    }
    const typeLabel = c.product_type === "fixed" ? "Fastpris" : (c.product_type === "variable" ? "Variabel (Spot)" : (c.product_type || "El-aftale"));
    const resLabel = c.resolution === "15m" ? "15 min" : (c.resolution === "1h" ? "1 time" : (c.resolution || ""));
    const pricesHtml = (c.prices && c.prices.length)
      ? c.prices.map((p) => `<li><span>${escHtml(p.name)}</span><strong>${p.variable ? "Spotpris (variabel)" : fmtOre(p.amount)}</strong></li>`).join("")
      : (c.surcharge != null ? `<li><span>Tillæg til spotpris</span><strong>${fmtOre(c.surcharge)}</strong></li>` : "");
    const feesHtml = (c.fees && c.fees.length)
      ? c.fees.map((f) => `<li><span>${escHtml(f.name)}</span><strong>${fmtKrMd(f.amount)}</strong></li>`).join("")
      : (c.subscription_monthly != null ? `<li><span>Abonnement</span><strong>${fmtKrMd(c.subscription_monthly)}</strong></li>` : "");
    const terms = [
      c.payment_conditions ? `Betaling: ${escHtml(c.payment_conditions)}` : "",
      c.binding_period ? `Binding: ${escHtml(c.binding_period)}` : "Ingen binding oplyst",
    ].filter(Boolean).join(" · ");

    box.innerHTML = `
      <div class="sl-preview-head">
        <strong>${escHtml(c.name)}</strong>
        <div class="sl-badges">
          <span class="pill blue">${escHtml(typeLabel)}</span>
          ${resLabel ? `<span class="pill">${escHtml(resLabel)}</span>` : ""}
        </div>
      </div>
      <div class="sl-preview-kpis">
        <div><span class="muted small">Tillæg / Fastpris</span><strong>${c.product_type === "fixed" && c.fixed_price ? fmtOre(c.fixed_price) : fmtOre(c.surcharge)}</strong></div>
        <div><span class="muted small">Abonnement</span><strong>${fmtKrMd(c.subscription_monthly)}</strong></div>
        <div><span class="muted small">Øvrige gebyrer</span><strong>${fmtKrMd(c.fees_monthly)}</strong></div>
      </div>
      ${pricesHtml ? `<div class="sl-preview-sec"><div class="muted small">Priskomponenter i aftalen (ekskl. moms):</div><ul>${pricesHtml}</ul></div>` : ""}
      ${feesHtml ? `<div class="sl-preview-sec"><div class="muted small">Abonnement &amp; betalingsgebyrer:</div><ul>${feesHtml}</ul></div>` : ""}
      <div class="muted small sl-preview-foot">
        <span>${terms}</span>
        ${c.link ? `<a href="${escHtml(c.link)}" target="_blank" rel="noopener">Åbn aftale ↗</a>` : ""}
      </div>
    `;
  };

  const updateSlSelectedBar = () => {
    const bar = document.getElementById("sl-selected-bar");
    if (!bar) return;
    const name = window._slMeta?.company_name || window._slMeta?.company_id;
    bar.innerHTML = name
      ? `Valgt udbyder: <strong>${escHtml(name)}</strong> <span class="muted small">(klik &ldquo;Gem strømudbyder&rdquo; for at aktivere)</span>`
      : `<span class="muted small">Ingen strømudbyder valgt endnu — klik på en aftale nedenfor.</span>`;
  };

  const renderSlCompanies = () => {
    const f = (document.getElementById("sl-filter").value || "").trim().toLowerCase();
    const listEl = document.getElementById("sl-company-list");
    const list = slAllCompanies.filter((c) => !f || c.name.toLowerCase().includes(f));
    if (!list.length) {
      listEl.innerHTML = `<div class="muted small" style="padding:10px">Ingen aftaler matcher filteret.</div>`;
      return;
    }
    listEl.innerHTML = list.map((c) => {
      const active = window._slMeta?.company_id === c.id;
      const tag = c.product_type === "fixed" ? "Fast" : "Spot";
      const sur = c.surcharge != null ? fmtOre(c.surcharge) : "";
      return `
        <button type="button" class="sl-item ${active ? "active" : ""}" data-id="${escHtml(c.id)}">
          <span class="sl-item-name">${escHtml(c.name)}</span>
          <span class="sl-item-meta">${tag}${sur ? ` · ${sur}` : ""}</span>
        </button>
      `;
    }).join("");

    listEl.querySelectorAll(".sl-item").forEach((btn) => {
      const comp = slAllCompanies.find((x) => x.id === btn.dataset.id);
      btn.onmouseenter = () => renderSlPreview(comp);
      btn.onfocus = () => renderSlPreview(comp);
      btn.onclick = () => {
        if (!comp) return;
        window._slMeta = { ...(window._slMeta || {}), company_id: comp.id, company_name: comp.name };
        renderSlCompanies();
        renderSlPreview(comp);
        updateSlSelectedBar();
      };
    });

    const selectedComp = slAllCompanies.find((x) => x.id === window._slMeta?.company_id) || list[0];
    if (selectedComp) renderSlPreview(selectedComp);
    updateSlSelectedBar();
  };

  document.getElementById("sl-filter").oninput = renderSlCompanies;
  document.getElementById("btn-sl-discover").onclick = async () => {
    const postal = document.getElementById("sl-postal").value.trim();
    const info = document.getElementById("sl-supplier-info");
    info.textContent = "Slår postnummer op hos Strømligning...";
    try {
      const res = await api("/api/prices/stromligning/discover", {
        method: "POST",
        body: JSON.stringify({ postal_code: postal }),
      });
      slAllCompanies = res.companies || [];
      const existing = slAllCompanies.find((x) => x.id === window._slMeta?.company_id) || slAllCompanies[0];
      window._slMeta = {
        lat: String(res.lat),
        lon: String(res.lon),
        supplier: res.supplier?.name || "",
        company_id: existing?.id || "",
        company_name: existing?.name || "",
      };
      document.getElementById("s-price-source").value = "stromligning";
      if (res.supplier?.price_area) document.getElementById("s-area").value = res.supplier.price_area;
      info.textContent = `✅ Fundet: ${res.city} (${res.postal}) · Netselskab: ${res.supplier?.name} (${res.supplier?.price_area}) · ${slAllCompanies.length} danske elprodukter klar!`;
      document.getElementById("sl-company-wrap").classList.remove("hidden");
      renderSlCompanies();
    } catch (err) {
      info.textContent = `❌ ${err.message}`;
    }
  };

  document.getElementById("btn-sl-save").onclick = async () => {
    const btn = document.getElementById("btn-sl-save");
    const info = document.getElementById("sl-supplier-info");
    if (!window._slMeta?.company_id) {
      info.textContent = "⚠️ Vælg først en strømudbyder fra listen.";
      return;
    }
    btn.disabled = true;
    const origText = btn.textContent;
    btn.textContent = "Gemmer...";
    try {
      await api("/api/settings", {
        method: "PUT",
        body: JSON.stringify({
          price_source: "stromligning",
          stromligning_postal: document.getElementById("sl-postal").value.trim(),
          stromligning_lat: window._slMeta?.lat || "",
          stromligning_lon: window._slMeta?.lon || "",
          stromligning_supplier: window._slMeta?.supplier || "",
          stromligning_company_id: window._slMeta.company_id,
          stromligning_company_name: window._slMeta.company_name || "",
          stromligning_forecasts: document.getElementById("sl-forecasts").checked ? "1" : "0",
          price_area: document.getElementById("s-area").value,
        }),
      });
      await refreshAll();
      loadSettings();
      info.textContent = `✅ Gemt! Aktiv udbyder: ${window._slMeta.company_name || window._slMeta.company_id} (${window._slMeta.supplier})`;
    } catch (err) {
      info.textContent = `❌ Kunne ikke gemme: ${err.message}`;
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  };

  document.getElementById("settings-form").onsubmit = async (e) => {
    e.preventDefault();
    const chosenId = window._slMeta?.company_id || "";
    const chosenName = window._slMeta?.company_name || "";
    await api("/api/settings", {
      method: "PUT",
      body: JSON.stringify({
        price_source: document.getElementById("s-price-source").value,
        stromligning_postal: document.getElementById("sl-postal").value.trim(),
        stromligning_lat: window._slMeta?.lat || "",
        stromligning_lon: window._slMeta?.lon || "",
        stromligning_supplier: window._slMeta?.supplier || "",
        stromligning_company_id: chosenId,
        stromligning_company_name: chosenName,
        stromligning_forecasts: document.getElementById("sl-forecasts").checked ? "1" : "0",
        price_area: document.getElementById("s-area").value,
        vat_rate: document.getElementById("s-vat").value,
        tariff_dkk: document.getElementById("s-tariff").value,
        ha_url: document.getElementById("s-ha-url").value,
        ha_token: document.getElementById("s-ha-token").value,
        phase_switch_enabled: document.getElementById("s-phase-switch").checked ? "1" : "0",
        fuse_protection_enabled: document.getElementById("s-fuse-protection")?.checked ? "1" : "0",
        auto_restart_charger_fault: document.getElementById("s-auto-restart")?.checked ? "1" : "0",
        ...(document.getElementById("s-notify-targets") ? { notify_targets: document.getElementById("s-notify-targets").value.trim() } : {}),
        phase_switch_delay_s: document.getElementById("s-phase-delay").value || "180",
        battery_grid_lock: document.getElementById("s-batt-lock").checked ? "1" : "0",
        solar_cloud_buffer_s: document.getElementById("s-cloud-buf").value || "180",
        dry_run: document.getElementById("s-dry-run")?.checked ? "true" : "false",
        refund_enabled: document.getElementById("s-refund-enabled")?.checked ? "1" : "0",
        refund_rate_kr: document.getElementById("s-refund-rate")?.value || "0.89",
        business_rate_kr: document.getElementById("s-business-rate")?.value || "3.81",
        business_cutoff_day: document.getElementById("s-business-cutoff")?.value || "0",
        ocpp_upstream_url: document.getElementById("s-ocpp-upstream")?.value?.trim() || "",
      }),
    });
    await refreshAll();
    loadSettings();
  };

  document.getElementById("btn-test-ha").onclick = async () => {
    const haUrl = document.getElementById("s-ha-url")?.value?.trim();
    const haTok = document.getElementById("s-ha-token")?.value?.trim();
    if (haUrl || haTok) {
      const patch = {};
      if (haUrl) patch.ha_url = haUrl;
      if (haTok) patch.ha_token = haTok;
      await api("/api/settings", { method: "PUT", body: JSON.stringify(patch) });
    }
    const res = await api("/api/ha/test", { method: "POST" });
    alert(res.connected ? `✅ ${res.message} (${res.url})` : `ℹ️ ${res.message}`);
    await refreshAll();
    loadSettings();
  };

  document.getElementById("btn-disconnect-ha").onclick = async () => {
    await api("/api/settings", { method: "PUT", body: JSON.stringify({ ha_url: "", ha_token: " " }) });
    await api("/api/ha/test", { method: "POST" });
    await refreshAll();
    loadSettings();
  };

  document.getElementById("add-circuit-form").onsubmit = async (e) => {
    e.preventDefault();
    await api("/api/circuits", {
      method: "POST",
      body: JSON.stringify({
        name: document.getElementById("cir-name").value,
        max_current_a: Number(document.getElementById("cir-amps").value || 25),
      }),
    });
    e.target.reset();
    loadSettings();
  };

  document.getElementById("apikey-form").onsubmit = async (e) => {
    e.preventDefault();
    const res = await api("/api/api-keys", {
      method: "POST",
      body: JSON.stringify({ name: document.getElementById("k-name").value, role: document.getElementById("k-role").value || "admin" }),
    });
    const box = document.getElementById("new-key-box");
    box.textContent = `Ny API-nøgle (vises kun én gang): ${res.api_key}`;
    box.classList.remove("hidden");
    e.target.reset();
    loadSettings();
  };

  document.getElementById("add-user-form").onsubmit = async (e) => {
    e.preventDefault();
    await api("/api/users", {
      method: "POST",
      body: JSON.stringify({
        username: document.getElementById("u-user").value,
        password: document.getElementById("u-pass").value,
        role: document.getElementById("u-role").value,
        rfid_tag: document.getElementById("u-rfid").value || null,
      }),
    });
    e.target.reset();
    loadSettings();
  };

  setupCatalogUI();
}

/* --- v0.2.0 Catalog & Public API Login Wizard --- */
let activeCatTab = "ev";
let cachedVehicleApis = [];

function setupCatalogUI() {
  const tabs = document.getElementById("cat-subtabs");
  if (!tabs) return;
  tabs.querySelectorAll("button").forEach((btn) => {
    btn.onclick = () => {
      activeCatTab = btn.dataset.cat;
      tabs.querySelectorAll("button").forEach((b) => {
        b.classList.toggle("primary", b === btn);
        b.classList.toggle("ghost", b !== btn);
      });
      document.getElementById("cat-wizard").classList.add("hidden");
      loadCatalogResults();
    };
  });
  let searchTimer = null;
  document.getElementById("cat-search").oninput = () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(loadCatalogResults, 180);
  };
  document.getElementById("cat-native-only").onchange = loadCatalogResults;

  // Hook into top tab switch to lazy-load catalog stats
  document.querySelectorAll("#nav-tabs .tab").forEach((t) => {
    t.addEventListener("click", () => {
      if (t.dataset.tab === "catalog") loadCatalogTab();
    });
  });
}

async function loadCatalogTab() {
  try {
    const sum = await api("/api/catalog/summary");
    document.getElementById("cat-stats").textContent =
      `${sum.ev_models_count} elbilmodeller · ${sum.vehicle_api_templates_count} bil-API'er · ${sum.charger_products_count} ladebokse (${sum.charger_templates_count} skabeloner) · ${sum.meter_products_count} solceller/målere (${sum.meter_templates_count} templates)`;
    if (!cachedVehicleApis.length) {
      cachedVehicleApis = await api("/api/catalog/vehicle-apis");
    }
    await loadCatalogResults();
  } catch (err) {
    console.error("Catalog load failed", err);
  }
}

async function loadCatalogResults() {
  const q = encodeURIComponent(document.getElementById("cat-search").value.trim());
  const nativeOnly = document.getElementById("cat-native-only").checked;
  const grid = document.getElementById("cat-results");
  grid.innerHTML = `<div class="muted small">Søger...</div>`;

  if (activeCatTab === "ev") {
    const items = await api(`/api/catalog/ev-models?q=${q}`);
    grid.innerHTML = items.slice(0, 80).map((m) => `
      <div class="cat-item">
        <div>
          <div class="cat-title">${m.brand} ${m.model}</div>
          <div class="cat-meta mt-sm">
            <span class="${m.chemistry === "LFP" ? "badge-lfp" : "badge-nmc"}">${m.chemistry}</span>
            <span>${m.battery_kwh} kWh</span>
            <span>${m.wltp_km} km WLTP</span>
            <span>${m.ac_kw} kW (${m.ac_phases}P)</span>
          </div>
        </div>
        <button class="btn small primary" onclick='openEvWizard(${JSON.stringify(m).replace(/'/g, "&#39;")})'>Tilføj & API-login</button>
      </div>
    `).join("") || `<div class="muted">Ingen elbiler matchede søgningen.</div>`;
  } else if (activeCatTab === "charger") {
    const items = await api(`/api/catalog/chargers?q=${q}&native_only=${nativeOnly}`);
    grid.innerHTML = items.slice(0, 80).map((c) => {
      const badge = c.support_tier === "native" ? `<span class="badge-native">Indbygget (${c.driver})</span>`
        : c.support_tier === "modbus" ? `<span class="badge-modbus">Modbus TCP</span>`
        : `<span class="badge-tpl">evcc-template</span>`;
      const models = (c.products || []).slice(0, 3).map((p) => `${p.brand} ${p.model}`.trim()).join(", ");
      const caps = (c.capabilities || []).join(" · ");
      return `
        <div class="cat-item">
          <div>
            <div class="cat-title">${(c.brands || [c.template]).slice(0, 2).join(" / ")} <span class="muted small">(${c.template})</span></div>
            <div class="cat-meta mt-sm">${badge} ${caps ? `<span>${caps}</span>` : ""}</div>
            <div class="muted small mt-sm">${models}</div>
          </div>
          <button class="btn small primary" onclick='openDeviceWizard("charger", ${JSON.stringify(c).replace(/'/g, "&#39;")})'>Tilslut lader</button>
        </div>`;
    }).join("") || `<div class="muted">Ingen ladebokse matchede søgningen.</div>`;
  } else {
    const items = await api(`/api/catalog/meters?q=${q}&native_only=${nativeOnly}`);
    grid.innerHTML = items.slice(0, 80).map((m) => {
      const badge = m.support_tier === "native" ? `<span class="badge-native">Indbygget (${m.driver})</span>`
        : m.support_tier === "modbus" ? `<span class="badge-modbus">Modbus TCP</span>`
        : `<span class="badge-tpl">evcc-template</span>`;
      const models = (m.products || []).slice(0, 3).map((p) => `${p.brand} ${p.model}`.trim()).join(", ");
      const usages = (m.usages || []).join(" · ");
      return `
        <div class="cat-item">
          <div>
            <div class="cat-title">${(m.brands || [m.template]).slice(0, 2).join(" / ")} <span class="muted small">(${m.template})</span></div>
            <div class="cat-meta mt-sm">${badge} ${usages ? `<span>${usages}</span>` : ""}</div>
            <div class="muted small mt-sm">${models}</div>
          </div>
          <button class="btn small primary" onclick='openDeviceWizard("meter", ${JSON.stringify(m).replace(/'/g, "&#39;")})'>Tilslut solcelle / måler</button>
        </div>`;
    }).join("") || `<div class="muted">Ingen invertere/elmålere matchede søgningen.</div>`;
  }
}

window.openEvWizard = (model) => {
  const box = document.getElementById("cat-wizard");
  const apiTpl = cachedVehicleApis.find((a) => a.template === model.api_template) || { driver: "manual", params: [], notes: "" };
  const fieldsHtml = (apiTpl.params || []).slice(0, 8).map((p) => `
    <label>${p.label}${p.required ? " *" : ""}
      <input data-param="${p.name}" type="${p.secret ? "password" : "text"}" value="${p.default ?? ""}" placeholder="${p.example || ""}" />
    </label>
  `).join("");
  const isTesla = apiTpl.driver === "tesla_fleet";
  box.innerHTML = `
    <div class="card-head">
      <h3>🚗 Tilføj ${model.brand} ${model.model} (${model.battery_kwh} kWh · ${model.chemistry})</h3>
      <button class="btn ghost small" onclick="document.getElementById('cat-wizard').classList.add('hidden')">Luk</button>
    </div>
    ${apiTpl.notes ? `<div class="wizard-note">${apiTpl.notes}</div>` : ""}
    <form id="wiz-ev-form">
      <div class="wizard-grid">
        <label>Bilnavn<input id="wiz-name" value="${model.brand} ${model.model}" required /></label>
        <label>API-forbindelse
          <select id="wiz-driver">
            ${isTesla ? `
              <option value="tesla_owner" selected>Tesla Gratis (kun data — ingen Fleet API)</option>
              <option value="tesla_fleet">Tesla Fleet API — Fuld styring + data (lås, klima, 80–100 % SoC-grænse)</option>
            ` : `
              <option value="${apiTpl.driver}" selected>${apiTpl.driver} (${model.api_template || "standard"})</option>
            `}
            ${window.haConnected ? `<option value="ha_bridge">Home Assistant Bridge (brug HA-sensorer)</option>` : ""}
            <option value="manual">Manuel (uden bil-API)</option>
          </select>
        </label>
        <label>Stelnummer (VIN)<input id="wiz-vin" placeholder="Valgfri / påkrævet til bil-API" /></label>
        <label>RFID-brik<input id="wiz-rfid" placeholder="Valgfri" /></label>
        ${isTesla ? `<label>Tesla Fleet Proxy URL (valgfri)<input data-param="command_proxy_url" placeholder="Fx https://api.teslemetry.com eller lokal tesla-http-proxy" /></label>` : ""}
        ${fieldsHtml}
      </div>
      <div class="form-row mt-sm">
        ${isTesla ? `<button type="button" class="btn ghost" id="btn-tesla-discover">🔍 Find mine Tesla-biler (VIN)</button>` : ""}
        <button type="submit" class="btn primary">🔒 Gem bil & krypter login</button>
      </div>
      <div id="wiz-discover-out" class="discover-list"></div>
    </form>
  `;
  box.classList.remove("hidden");
  box.scrollIntoView({ behavior: "smooth", block: "nearest" });

  if (isTesla) {
    document.getElementById("btn-tesla-discover").onclick = async () => {
      const cfg = { driver: document.getElementById("wiz-driver").value };
      box.querySelectorAll("[data-param]").forEach((el) => { if (el.value) cfg[el.dataset.param] = el.value; });
      try {
        const res = await api("/api/discover/tesla", { method: "POST", body: JSON.stringify(cfg) });
        document.getElementById("wiz-discover-out").innerHTML = (res.vehicles || []).map((v) =>
          `<button type="button" class="btn small" data-vin="${escapeHtml(v.vin)}" data-name="${escapeHtml(v.name)}" onclick="document.getElementById('wiz-vin').value=this.dataset.vin;document.getElementById('wiz-name').value=this.dataset.name">${escapeHtml(v.name)} (${escapeHtml(v.vin)})</button>`
        ).join("") || `<span class="muted small">Ingen biler fundet på kontoen.</span>`;
      } catch (err) {
        alert(err.message);
      }
    };
  }

  document.getElementById("wiz-ev-form").onsubmit = async (e) => {
    e.preventDefault();
    const apiConfig = {};
    box.querySelectorAll("[data-param]").forEach((el) => { if (el.value) apiConfig[el.dataset.param] = el.value; });
    await api("/api/vehicles", {
      method: "POST",
      body: JSON.stringify({
        name: document.getElementById("wiz-name").value,
        model_key: model.id,
        capacity_kwh: model.battery_kwh,
        chemistry: model.chemistry.toLowerCase(),
        api_driver: document.getElementById("wiz-driver").value,
        api_template: model.api_template || "",
        api_config: apiConfig,
        vin: document.getElementById("wiz-vin").value.trim(),
        rfid_tag: document.getElementById("wiz-rfid").value.trim() || null,
      }),
    });
    box.classList.add("hidden");
    await refreshAll();
    alert("Bil tilføjet! Loginoplysninger er gemt krypteret.");
  };
};

window.openDeviceWizard = (kind, tpl) => {
  const box = document.getElementById("cat-wizard");
  const title = (tpl.brands || [tpl.template]).slice(0, 2).join(" / ");
  const fieldsHtml = (tpl.params || []).slice(0, 10).map((p) => `
    <label>${p.label}${p.required ? " *" : ""}
      <input data-param="${p.name}" type="${p.secret ? "password" : (p.type === "number" ? "number" : "text")}" value="${p.default ?? ""}" placeholder="${p.example || ""}" />
    </label>
  `).join("");
  const canDiscover = kind === "charger" && (tpl.driver === "zaptec" || tpl.driver === "easee");
  const canHaSolar = kind !== "charger" && tpl.driver === "ha_bridge";
  const supports1p3p = (tpl.capabilities || []).includes("1p3p");
  box.innerHTML = `
    <div class="card-head">
      <h3>${kind === "charger" ? "⚡" : "☀️"} Konfigurér ${title} (${tpl.template})</h3>
      <button class="btn ghost small" onclick="document.getElementById('cat-wizard').classList.add('hidden')">Luk</button>
    </div>
    ${tpl.notes ? `<div class="wizard-note">${tpl.notes}</div>` : ""}
    <form id="wiz-dev-form">
      <div class="wizard-grid">
        <label>Navn<input id="wiz-dname" value="${title}" required /></label>
        ${kind === "charger" ? `
          <label>Maks strøm (A)<input id="wiz-maxa" type="number" value="16" min="6" max="32" /></label>
          <label>Hovedsikring (A)<input id="wiz-fusea" type="number" value="25" min="10" max="63" /></label>
          <label class="inline-check"><input type="checkbox" id="wiz-1p3p" ${supports1p3p ? "checked" : ""} /> Understøtter 1P↔3P faseskift</label>
        ` : `
          <label class="inline-check"><input type="checkbox" id="wiz-battlock" checked /> Lås husbatteri ved netladning</label>
          <label>Skybuffer (s)<input id="wiz-cloud" type="number" value="180" min="0" max="600" /></label>
        `}
        ${fieldsHtml}
      </div>
      <div class="form-row mt-sm">
        ${canDiscover ? `<button type="button" class="btn ghost" id="btn-dev-discover">🔍 Log ind & find mine ladere</button>` : ""}
        ${canHaSolar ? `<button type="button" class="btn ghost" id="btn-ha-solar-discover">🏠 Hent sol/måler-sensorer fra HA</button>` : ""}
        <button type="button" class="btn ghost" id="btn-dev-test">🔌 Test forbindelse</button>
        <button type="submit" class="btn primary">🔒 Gem & krypter login</button>
      </div>
      <div id="wiz-discover-out" class="discover-list"></div>
    </form>
  `;
  box.classList.remove("hidden");
  box.scrollIntoView({ behavior: "smooth", block: "nearest" });

  document.getElementById("btn-dev-test").onclick = async () => {
    const cfg = {};
    box.querySelectorAll("[data-param]").forEach((el) => { if (el.value) cfg[el.dataset.param] = el.value; });
    try {
      const res = await api("/api/test/device", { method: "POST", body: JSON.stringify({ driver: tpl.driver, config: cfg }) });
      alert(`✅ ${res.summary}`);
    } catch (err) {
      alert(`❌ ${err.message}`);
    }
  };

  if (canHaSolar) {
    document.getElementById("btn-ha-solar-discover").onclick = async () => {
      const out = document.getElementById("wiz-discover-out");
      out.innerHTML = `<span class="muted small">Søger i Home Assistant-sensorer…</span>`;
      try {
        const res = await api("/api/ha/solar-entities");
        const list = res.entities || [];
        if (!list.length) {
          out.innerHTML = `<span class="muted small">Ingen sol-, net- eller batterisensorer fundet i HA.</span>`;
          return;
        }
        out.innerHTML = `
          <div class="muted small" style="margin-bottom:6px">Fandt ${list.length} relevante sensorer. Klik på et felt-ikon for at sætte sensoren ind:</div>
          <div style="max-height:220px;overflow-y:auto;display:grid;gap:5px">
            ${list.slice(0, 60).map((e) => `
              <div class="discover-item" style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                <div><strong>${escapeHtml(e.name)}</strong> <span class="muted small">(${escapeHtml(e.entity_id)} = ${escapeHtml(e.state)} ${escapeHtml(e.unit)})</span></div>
                <div style="display:flex;gap:4px">
                  <button type="button" class="btn ghost small" onclick="document.querySelector('[data-param=pv_entity]').value='${escapeHtml(e.entity_id)}'">☀️ Sol</button>
                  <button type="button" class="btn ghost small" onclick="document.querySelector('[data-param=grid_entity]').value='${escapeHtml(e.entity_id)}'">⚡ Net</button>
                  <button type="button" class="btn ghost small" onclick="document.querySelector('[data-param=battery_power_entity]').value='${escapeHtml(e.entity_id)}'">🔋 Bat W</button>
                  <button type="button" class="btn ghost small" onclick="document.querySelector('[data-param=battery_soc_entity]').value='${escapeHtml(e.entity_id)}'">📊 Bat %</button>
                </div>
              </div>
            `).join("")}
          </div>
        `;
      } catch (err) {
        out.innerHTML = `<span class="muted small" style="color:var(--tx-f87171)">${escapeHtml(err.message)}</span>`;
      }
    };
  }

  if (canDiscover) {
    document.getElementById("btn-dev-discover").onclick = async () => {
      const cfg = { driver: tpl.driver };
      box.querySelectorAll("[data-param]").forEach((el) => { if (el.value) cfg[el.dataset.param] = el.value; });
      try {
        const res = await api("/api/discover/chargers", { method: "POST", body: JSON.stringify(cfg) });
        document.getElementById("wiz-discover-out").innerHTML = (res.chargers || []).map((c) =>
          `<button type="button" class="btn small" onclick="const el=document.querySelector('[data-param=id],[data-param=charger]');if(el)el.value=this.dataset.cid;document.getElementById('wiz-dname').value=this.dataset.name" data-cid="${escapeHtml(c.id)}" data-name="${escapeHtml(c.name)}">${escapeHtml(c.name)} (${escapeHtml(c.serial || c.id)})</button>`
        ).join("") || `<span class="muted small">Ingen ladere fundet på kontoen.</span>`;
      } catch (err) {
        alert(err.message);
      }
    };
  }

  document.getElementById("wiz-dev-form").onsubmit = async (e) => {
    e.preventDefault();
    const cfg = {};
    box.querySelectorAll("[data-param]").forEach((el) => { if (el.value) cfg[el.dataset.param] = el.value; });
    if (kind === "charger") {
      await api("/api/chargers", {
        method: "POST",
        body: JSON.stringify({
          name: document.getElementById("wiz-dname").value,
          driver: tpl.driver,
          template_id: tpl.template,
          max_current: Number(document.getElementById("wiz-maxa").value || 16),
          main_fuse_a: Number(document.getElementById("wiz-fusea").value || 25),
          supports_phase_switch: document.getElementById("wiz-1p3p").checked,
          config: cfg,
        }),
      });
    } else {
      await api("/api/solar", {
        method: "POST",
        body: JSON.stringify({
          name: document.getElementById("wiz-dname").value,
          driver: tpl.driver,
          template_id: tpl.template,
          battery_grid_lock: document.getElementById("wiz-battlock").checked,
          cloud_buffer_s: Number(document.getElementById("wiz-cloud").value || 180),
          config: cfg,
        }),
      });
    }
    box.classList.add("hidden");
    await refreshAll();
    alert("Enhed gemt og tilsluttet! Loginoplysninger er gemt krypteret.");
  };
};

// Settings sub-tabs switcher (full-width clean sections)
const WP_DAYS = ["Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag"];

window.openWeekScheduleTab = () => {
  document.querySelector('#nav-tabs .tab[data-tab="settings"]')?.click();
  document.querySelector('#settings-subnav .subtab[data-sub="schedule"]')?.click();
};

let wpDraft = {};
let wpAutoSaveTimer = null;

function _wpDefaults() {
  const vid = document.getElementById("wp-vehicle")?.value;
  const v = (vid && state?.vehicles?.[vid]) ? state.vehicles[vid] : Object.values(state?.vehicles || {})[0];
  return {
    soc: Math.round(Number(v?.target_soc ?? 100)),
    time: String(v?.ready_by || "06:15").slice(0, 5),
  };
}

function renderWeekPlanCards() {
  const grid = document.getElementById("wp-days-grid");
  if (!grid) return;
  const defs = _wpDefaults();
  const timePills = ["06:15", "06:30", "07:00", "07:30", "08:00", "09:00"];
  const socPills = [70, 80, 90, 100];
  grid.innerHTML = WP_DAYS.map((dayName, idx) => {
    const k = String(idx);
    const d = wpDraft[k] || { enabled: idx < 5, ready_by: idx < 5 ? defs.time : "09:00", target_soc: defs.soc };
    const on = !!d.enabled;
    const t = String(d.ready_by || "07:00").slice(0, 5);
    const soc = Math.round(Number(d.target_soc || 80));
    const [hh, mm] = t.split(":").map(Number);
    const pctDay = Math.min(98, Math.max(4, (((hh || 7) * 60 + (mm || 0)) / 1440) * 100));
    const winStart = Math.max(0, pctDay - 18);
    return `
      <div class="cal-day ${on ? "is-on" : "is-off"}" data-day="${k}">
        <button type="button" class="cal-day-head" onclick="toggleWeekCalDay('${k}')">
          <span>${dayName}</span>
          <span class="cal-badge">${on ? "Aktiv" : "Fri"}</span>
        </button>
        <div class="cal-day-body">
          <div class="cal-hero">
            <span class="cal-hero-time">${on ? t : "–"}</span>
            <span class="cal-hero-soc">${on ? `${soc} %` : "Ingen"}</span>
          </div>
          <div class="cal-bar"><div class="cal-bar-fill" style="width:${on ? soc : 0}%"></div></div>
          <div class="cal-timeline" title="Forventet ladevindue frem til kl. ${t}">
            ${on ? `<div class="cal-tl-win" style="left:${winStart}%;width:${pctDay - winStart}%"></div><div class="cal-tl-dot" style="left:${pctDay}%"></div>` : ""}
          </div>
          <div class="cal-pills">
            ${timePills.map((tp) => `<button type="button" class="cal-pill ${t === tp && on ? "active" : ""}" onclick="setWeekCalTime('${k}','${tp}')">${tp}</button>`).join("")}
          </div>
          <input type="time" class="cal-custom-time" value="${t}" onchange="setWeekCalTime('${k}', this.value)" title="Valgfrit klokkeslæt" />
          <div class="cal-pills soc">
            ${socPills.map((sp) => `<button type="button" class="cal-pill ${soc === sp && on ? "soc-active" : ""}" onclick="setWeekCalSoc('${k}',${sp})">${sp}%</button>`).join("")}
          </div>
        </div>
      </div>
    `;
  }).join("");
}

function scheduleWeekPlanAutoSave() {
  const st = document.getElementById("wp-status");
  if (st) st.textContent = "⏳ Gemmer ugeplanen...";
  clearTimeout(wpAutoSaveTimer);
  wpAutoSaveTimer = setTimeout(() => saveWeekPlanNow(true), 450);
}

window.toggleWeekCalDay = function (k) {
  wpDraft[k] = wpDraft[k] || { enabled: false, ready_by: "07:00", target_soc: 80 };
  wpDraft[k].enabled = !wpDraft[k].enabled;
  if (wpDraft[k].enabled) document.getElementById("wp-enabled").checked = true;
  renderWeekPlanCards();
  scheduleWeekPlanAutoSave();
};

window.setWeekCalTime = function (k, val) {
  if (!val) return;
  wpDraft[k] = wpDraft[k] || { enabled: true, ready_by: "07:00", target_soc: 80 };
  wpDraft[k].enabled = true;
  wpDraft[k].ready_by = val.slice(0, 5);
  document.getElementById("wp-enabled").checked = true;
  renderWeekPlanCards();
  scheduleWeekPlanAutoSave();
};

window.setWeekCalSoc = function (k, soc) {
  wpDraft[k] = wpDraft[k] || { enabled: true, ready_by: "07:00", target_soc: 80 };
  wpDraft[k].enabled = true;
  wpDraft[k].target_soc = Number(soc);
  document.getElementById("wp-enabled").checked = true;
  renderWeekPlanCards();
  scheduleWeekPlanAutoSave();
};

async function saveWeekPlanNow(silent = false) {
  const vid = document.getElementById("wp-vehicle")?.value;
  if (!vid) return;
  const enabled = document.getElementById("wp-enabled").checked;
  await api(`/api/vehicles/${vid}`, {
    method: "PATCH",
    body: JSON.stringify({ week_plan_enabled: enabled, week_plan: wpDraft }),
  });
  await refreshAll();
  const st = document.getElementById("wp-status");
  if (st) st.textContent = enabled ? "✅ Ugeplanen er gemt og bruges i ladeplanen!" : "✅ Gemt (ugeplanen er sat på pause).";
  if (!silent) loadWeekPlanEditor();
}

function loadWeekPlanEditor() {
  const sel = document.getElementById("wp-vehicle");
  const grid = document.getElementById("wp-days-grid");
  if (!sel || !grid || !state) return;
  const vehs = Object.values(state.vehicles || {});
  if (!vehs.length) {
    grid.innerHTML = `<div class="muted small">Tilføj en bil først.</div>`;
    return;
  }
  const curId = sel.value && state.vehicles[sel.value] ? sel.value : vehs[0].id;
  sel.innerHTML = vehs.map((v) => `<option value="${v.id}" ${v.id === curId ? "selected" : ""}>${escapeHtml(v.name)}</option>`).join("");
  const v = state.vehicles[curId];
  const isSmartAuto = String(v.charge_mode || "smart") === "smart" && !v.week_plan_enabled;
  const wpChk = document.getElementById("wp-enabled");
  wpChk.checked = !!v.week_plan_enabled;
  wpChk.disabled = isSmartAuto;
  const wp = (v.week_plan && typeof v.week_plan === "object") ? v.week_plan : {};
  const defs = _wpDefaults();
  wpDraft = {};
  WP_DAYS.forEach((_, idx) => {
    const k = String(idx);
    const d = wp[k] || { enabled: idx < 5, ready_by: idx < 5 ? defs.time : "09:00", target_soc: defs.soc };
    wpDraft[k] = { enabled: !!d.enabled, ready_by: String(d.ready_by || defs.time).slice(0, 5), target_soc: Math.round(Number(d.target_soc || defs.soc)) };
  });
  renderWeekPlanCards();
  const st = document.getElementById("wp-status");
  if (st) st.textContent = isSmartAuto
    ? "🔒 Ugeplanen er slået fra, fordi bilen står i ⚡ Smart (billigst). Vælg 📅 Ugeplan øverst på Overblik for at bruge den."
    : (v.active_schedule_label ? `Næste planlagte afgang fra ugeplanen: ${v.active_schedule_label}` : "Ugeplanen er ikke i brug.");

  // Also populate Commute Advisor fields (multi-profile aware) for the selected vehicle
  const cm = (v.commute_config && typeof v.commute_config === "object") ? v.commute_config : {};
  const cmEn = document.getElementById("cm-enabled");
  if (cmEn) cmEn.checked = !!cm.enabled;
  if (document.getElementById("cm-home")) document.getElementById("cm-home").value = cm.home_address || "";
  if (document.getElementById("cm-whkm")) document.getElementById("cm-whkm").value = cm.wh_per_km || 175;
  if (document.getElementById("cm-comfort")) document.getElementById("cm-comfort").value = cm.comfort_soc || 35;
  if (document.getElementById("cm-preheat")) document.getElementById("cm-preheat").checked = cm.preheat_enabled !== false;
  if (document.getElementById("cm-rot-mode")) document.getElementById("cm-rot-mode").value = cm.rotation_mode || "auto_week";

  if (Array.isArray(cm.profiles) && cm.profiles.length) {
    window._cmProfiles = cm.profiles.map((p) => ({ ...p, days: [...(p.days || [0, 1, 2, 3, 4])] }));
  } else {
    window._cmProfiles = [{
      id: "p1",
      name: cm.dest_label ? String(cm.dest_label).slice(0, 26) : "Standard pendling",
      dest_address: cm.dest_address || "",
      dest_label: cm.dest_label || cm.dest_address || "",
      dest_lat: cm.dest_lat ?? null,
      dest_lon: cm.dest_lon ?? null,
      route_coords: cm.route_coords || [],
      duration_min: cm.duration_min ?? null,
      round_trip_km: cm.round_trip_km || 0,
      days: cm.days || [0, 1, 2, 3, 4],
      weeks: "all",
    }];
  }
  window._cmEditIdx = Math.min(window._cmEditIdx || 0, window._cmProfiles.length - 1);
  renderCmProfileEditor();
}

function captureCurrentCmProfileFromForm() {
  const prof = (window._cmProfiles || [])[window._cmEditIdx || 0];
  if (!prof) return;
  const days = [];
  document.querySelectorAll("#cm-days-pills button.active").forEach((b) => days.push(Number(b.dataset.day)));
  const r = window._lastRouteRes || {};
  prof.name = (document.getElementById("cm-prof-name")?.value || prof.name || "Pendlerplan").trim().slice(0, 32);
  prof.weeks = document.getElementById("cm-prof-weeks")?.value || "all";
  prof.dest_address = (document.getElementById("cm-dest")?.value || "").trim();
  prof.dest_label = r.dest_label || prof.dest_label || prof.dest_address;
  if (r.dest_lat != null) prof.dest_lat = r.dest_lat;
  if (r.dest_lon != null) prof.dest_lon = r.dest_lon;
  if (r.route_coords?.length) prof.route_coords = r.route_coords;
  if (r.duration_min != null) prof.duration_min = r.duration_min;
  prof.round_trip_km = Number(document.getElementById("cm-km")?.value || 0);
  prof.days = days;
}

function renderCmProfileEditor() {
  const bar = document.getElementById("cm-profiles-bar");
  const profs = window._cmProfiles || [];
  const idx = Math.max(0, Math.min(window._cmEditIdx || 0, profs.length - 1));
  window._cmEditIdx = idx;
  const prof = profs[idx];
  if (bar) {
    bar.innerHTML = profs.map((p, i) => {
      const wk = p.weeks === "odd" ? " (ulige)" : (p.weeks === "even" ? " (lige)" : "");
      return `<button type="button" class="dep-chip ${i === idx ? "active" : ""}" onclick="selectCmProfileTab(${i})">📍 ${escapeHtml(p.name || `Plan ${i + 1}`)}${wk}</button>`;
    }).join("");
  }
  const delBtn = document.getElementById("btn-cm-del-prof");
  if (delBtn) delBtn.style.display = profs.length > 1 ? "" : "none";
  if (!prof) return;
  window._lastRouteRes = null;
  if (document.getElementById("cm-prof-name")) document.getElementById("cm-prof-name").value = prof.name || "";
  if (document.getElementById("cm-prof-weeks")) document.getElementById("cm-prof-weeks").value = prof.weeks || "all";
  if (document.getElementById("cm-dest")) document.getElementById("cm-dest").value = prof.dest_address || "";
  if (document.getElementById("cm-km")) document.getElementById("cm-km").value = prof.round_trip_km || "";
  const activeDays = new Set((prof.days || [0, 1, 2, 3, 4]).map(Number));
  document.querySelectorAll("#cm-days-pills button").forEach((b) => {
    b.classList.toggle("active", activeDays.has(Number(b.dataset.day)));
  });
  const ri = document.getElementById("cm-route-info");
  if (ri) ri.textContent = prof.dest_label ? `Gemt rute: ${prof.dest_label} (${prof.round_trip_km} km tur/retur)` : "";
}

window.selectCmProfileTab = function (i) {
  captureCurrentCmProfileFromForm();
  window._cmEditIdx = i;
  renderCmProfileEditor();
};

window.switchCommuteProfile = async function (vid, rotationMode, profileId) {
  const existing = state?.vehicles?.[vid]?.commute_config || {};
  const nextCm = {
    ...existing,
    rotation_mode: rotationMode,
    ...(profileId ? { active_profile_id: profileId } : {}),
  };
  _commuteMapKey = "";
  await api(`/api/vehicles/${vid}`, { method: "PATCH", body: JSON.stringify({ commute_config: nextCm }) });
  await refreshAll();
};

document.getElementById("btn-cm-add-prof")?.addEventListener("click", () => {
  captureCurrentCmProfileFromForm();
  const profs = window._cmProfiles || [];
  if (profs.length >= 4) return;
  if (profs.length === 1 && profs[0].weeks === "all") profs[0].weeks = "odd";
  profs.push({
    id: `p${Date.now().toString(36).slice(-4)}`,
    name: profs.length === 1 ? "Pendlerplads (samkørsel)" : `Pendlerplan ${profs.length + 1}`,
    dest_address: "",
    dest_label: "",
    dest_lat: null,
    dest_lon: null,
    route_coords: [],
    duration_min: null,
    round_trip_km: 0,
    days: [0, 1, 2, 3, 4],
    weeks: profs.length === 1 ? "even" : "all",
  });
  window._cmEditIdx = profs.length - 1;
  renderCmProfileEditor();
});

document.getElementById("btn-cm-del-prof")?.addEventListener("click", () => {
  const profs = window._cmProfiles || [];
  if (profs.length <= 1) return;
  profs.splice(window._cmEditIdx || 0, 1);
  window._cmEditIdx = 0;
  renderCmProfileEditor();
});

document.querySelectorAll("#cm-days-pills button").forEach((b) => {
  b.onclick = () => b.classList.toggle("active");
});

function bindPlaceAutocomplete(inputId, boxId, autoRoute = false) {
  const inp = document.getElementById(inputId);
  const box = document.getElementById(boxId);
  if (!inp || !box) return;
  let tmr = null;
  inp.addEventListener("input", () => {
    clearTimeout(tmr);
    const q = inp.value.trim();
    if (q.length < 3) { box.classList.add("hidden"); return; }
    tmr = setTimeout(async () => {
      try {
        const items = await api(`/api/commute/suggest?q=${encodeURIComponent(q)}`);
        if (!items || !items.length) { box.classList.add("hidden"); return; }
        box.innerHTML = items.map((it) => `
          <div class="place-opt" data-label="${escapeHtml(it.label)}">
            <strong>📍 ${escapeHtml(it.name)}</strong>
            <span>${escapeHtml(it.subtitle || it.label)}</span>
          </div>
        `).join("");
        box.classList.remove("hidden");
        box.querySelectorAll(".place-opt").forEach((opt) => {
          opt.onclick = () => {
            inp.value = opt.dataset.label;
            box.classList.add("hidden");
            if (autoRoute) document.getElementById("btn-cm-route")?.click();
          };
        });
      } catch {
        box.classList.add("hidden");
      }
    }, 280);
  });
  document.addEventListener("click", (ev) => {
    if (!inp.contains(ev.target) && !box.contains(ev.target)) box.classList.add("hidden");
  });
}
bindPlaceAutocomplete("cm-home", "cm-home-suggest", false);
bindPlaceAutocomplete("cm-dest", "cm-dest-suggest", true);

document.getElementById("btn-cm-route")?.addEventListener("click", async () => {
  const info = document.getElementById("cm-route-info");
  const home = document.getElementById("cm-home").value.trim();
  const dest = document.getElementById("cm-dest").value.trim();
  if (!dest) { alert("Indtast en destinationsadresse (fx arbejde eller by)."); return; }
  info.textContent = "Beregner kørerute via OpenStreetMap / OSRM...";
  try {
    const res = await api("/api/commute/route", {
      method: "POST",
      body: JSON.stringify({ home_address: home, dest_address: dest }),
    });
    document.getElementById("cm-km").value = res.round_trip_km;
    document.getElementById("cm-enabled").checked = true;
    window._lastRouteRes = res;
    info.textContent = `✅ Rute fundet: ${res.one_way_km} km hver vej (${res.round_trip_km} km tur/retur${res.duration_min ? ` · ~${res.duration_min} min` : ""}) → ${res.dest_label}`;
  } catch (err) {
    info.textContent = `❌ ${err.message}`;
  }
});

document.getElementById("btn-cm-save")?.addEventListener("click", async () => {
  const vid = document.getElementById("wp-vehicle")?.value;
  if (!vid) return;
  captureCurrentCmProfileFromForm();
  const profs = window._cmProfiles || [];
  const p0 = profs[0] || {};
  const existingCm = state?.vehicles?.[vid]?.commute_config || {};
  const r = window._lastRouteRes || {};
  const cmCfg = {
    ...existingCm,
    enabled: document.getElementById("cm-enabled").checked,
    home_address: document.getElementById("cm-home").value.trim(),
    home_label: r.home_label || existingCm.home_label || "Hjem",
    home_lat: r.home_lat ?? existingCm.home_lat ?? null,
    home_lon: r.home_lon ?? existingCm.home_lon ?? null,
    dest_address: p0.dest_address || "",
    dest_label: p0.dest_label || p0.dest_address || "",
    dest_lat: p0.dest_lat ?? existingCm.dest_lat ?? null,
    dest_lon: p0.dest_lon ?? existingCm.dest_lon ?? null,
    route_coords: p0.route_coords || existingCm.route_coords || [],
    duration_min: p0.duration_min ?? existingCm.duration_min ?? null,
    round_trip_km: Number(p0.round_trip_km || 0),
    days: p0.days || [0, 1, 2, 3, 4],
    profiles: profs,
    rotation_mode: document.getElementById("cm-rot-mode")?.value || "auto_week",
    active_profile_id: existingCm.active_profile_id || p0.id || "p1",
    wh_per_km: Number(document.getElementById("cm-whkm").value || 175),
    comfort_soc: Number(document.getElementById("cm-comfort")?.value || 35),
    preheat_enabled: document.getElementById("cm-preheat") ? document.getElementById("cm-preheat").checked : true,
  };
  _commuteMapKey = ""; // force map re-fit on next render
  await api(`/api/vehicles/${vid}`, {
    method: "PATCH",
    body: JSON.stringify({ commute_config: cmCfg }),
  });
  await refreshAll();
  const st = document.getElementById("cm-status");
  if (st) st.textContent = "✅ Pendling gemt! Se din 7-dages lade-rådgiver på Overblik.";
});

document.getElementById("wp-vehicle")?.addEventListener("change", loadWeekPlanEditor);
document.getElementById("wp-enabled")?.addEventListener("change", () => scheduleWeekPlanAutoSave());

document.querySelectorAll("#wp-presets [data-wpreset]").forEach((btn) => {
  btn.addEventListener("click", () => {
    const p = btn.dataset.wpreset;
    const defs = _wpDefaults();
    document.getElementById("wp-enabled").checked = true;
    for (let i = 0; i < 7; i++) {
      const k = String(i);
      if (p === "weekdays") wpDraft[k] = { enabled: i < 5, ready_by: defs.time, target_soc: defs.soc };
      else if (p === "early") wpDraft[k] = { enabled: i < 5, ready_by: "06:30", target_soc: defs.soc };
      else if (p === "all") wpDraft[k] = { enabled: true, ready_by: i < 5 ? defs.time : "09:30", target_soc: defs.soc };
      else if (p === "sunday100") {
        wpDraft[k] = wpDraft[k] || { enabled: i < 5, ready_by: defs.time, target_soc: defs.soc };
        if (i === 6) wpDraft[k] = { enabled: true, ready_by: "09:00", target_soc: 100 };
      }
    }
    renderWeekPlanCards();
    scheduleWeekPlanAutoSave();
  });
});

document.getElementById("btn-wp-copy-weekdays")?.addEventListener("click", () => {
  const defs = _wpDefaults();
  const mon = wpDraft["0"] || { enabled: true, ready_by: defs.time, target_soc: defs.soc };
  for (let i = 1; i <= 4; i++) wpDraft[String(i)] = { ...mon };
  document.getElementById("wp-enabled").checked = true;
  renderWeekPlanCards();
  scheduleWeekPlanAutoSave();
});

document.getElementById("btn-wp-save")?.addEventListener("click", () => saveWeekPlanNow(false));

document.querySelectorAll("#settings-subnav .subtab").forEach((btn) => {
  btn.onclick = () => {
    if (btn.dataset.href) { location.href = btn.dataset.href; return; }  // own page (fx Fjernadgang → /tailscale)
    const sub = btn.dataset.sub;
    document.querySelectorAll("#settings-subnav .subtab").forEach((b) => b.classList.toggle("active", b === btn));
    document.querySelectorAll("#tab-settings .settings-pane").forEach((p) => p.classList.toggle("hidden", p.dataset.pane !== sub));
    if (sub === "schedule") loadWeekPlanEditor();
    if (sub === "updates") checkSystemUpdate();
    if (sub === "beskeder") loadPushSettings();
    if (sub === "security") loadSecurity();
  };
});

window.addEventListener("resize", () => {
  if (pricesData) renderPriceChart();
});
// Redraw when the chart's box changes width (the page settling after load, a tab becoming visible).
if ("ResizeObserver" in window) {
  let _pcW = 0, _pcRaf = 0;
  const _pcEl = document.getElementById("price-chart");
  if (_pcEl) new ResizeObserver((entries) => {
    const w = Math.round(entries[0].contentRect.width);
    if (!w || w === _pcW) return;
    _pcW = w;
    cancelAnimationFrame(_pcRaf);
    _pcRaf = requestAnimationFrame(() => { if (pricesData) renderPriceChart(); });
  }).observe(_pcEl);
}

let _armedVehBtn = null;
let _armedVehInterval = null;

function _disarmVehBtn() {
  if (_armedVehInterval) {
    clearInterval(_armedVehInterval);
    _armedVehInterval = null;
  }
  if (_armedVehBtn) {
    _armedVehBtn.classList.remove("is-armed");
    const lbl = _armedVehBtn.querySelector(".hc-cmd-lbl");
    if (lbl) lbl.textContent = _armedVehBtn.dataset.label || "";
    _armedVehBtn = null;
  }
}

window.armVehCmd = async (btn) => {
  if (!btn || btn.disabled) return;
  if (_armedVehBtn === btn) {
    const vid = btn.dataset.vid;
    const cmd = btn.dataset.cmd;
    let params = {};
    try { params = JSON.parse(btn.dataset.params || "{}"); } catch (_) {}
    _disarmVehBtn();
    btn.disabled = true;
    const lbl = btn.querySelector(".hc-cmd-lbl");
    if (lbl) lbl.textContent = "Sender…";
    await window.sendVehCmd(vid, cmd, params);
    return;
  }
  _disarmVehBtn();
  _armedVehBtn = btn;
  btn.classList.add("is-armed");
  let secs = 5;
  const lbl = btn.querySelector(".hc-cmd-lbl");
  const confirmTxt = btn.dataset.confirm || "Bekræft?";
  if (lbl) lbl.textContent = `${confirmTxt} (${secs}s)`;
  _armedVehInterval = setInterval(() => {
    secs -= 1;
    if (secs <= 0 || !document.body.contains(btn)) {
      _disarmVehBtn();
    } else if (lbl) {
      lbl.textContent = `${confirmTxt} (${secs}s)`;
    }
  }, 1000);
};

window.sendVehCmd = async (vid, command, params = {}) => {
  try {
    const res = await api(`/api/vehicles/${vid}/command`, {
      method: "POST",
      body: JSON.stringify({ command, params }),
    });
    if (!res?.ok) {
      alert(`Bilkommando '${command}' fejlede: ${res?.error || res?.reason || "ukendt fejl"}`);
    }
    await refreshAll();
  } catch (err) {
    alert(`Kunne ikke sende '${command}': ${err.message}`);
  }
};

window.checkSystemUpdate = async () => {
  const badge = document.getElementById("upd-status-badge");
  const info = document.getElementById("upd-info-box");
  const list = document.getElementById("upd-commits-list");
  if (badge) badge.textContent = "Tjekker…";
  try {
    const d = await api("/api/system/update/check");
    if (!d.ok) {
      if (badge) badge.textContent = "Kunne ikke tjekke";
      if (info) info.innerHTML = `<div class="alert">${escapeHtml(d.error || "Ingen forbindelse til GitHub")}</div>`;
      return;
    }
    if (badge) {
      badge.textContent = d.update_available ? `⬆️ Ny opdatering (${d.latest_commit})` : "✅ Opdateret";
      badge.className = `pill ${d.update_available ? "warn" : "charging"}`;
    }
    if (info) {
      info.innerHTML = `<div class="muted small">Installeret version: <strong>v${escapeHtml(d.current_version)}</strong> (<code>${escapeHtml(d.installed_commit)}</code>) · Seneste på GitHub: <strong><code>${escapeHtml(d.latest_commit)}</code></strong></div>`;
    }
    if (list) {
      list.innerHTML = `<h3 class="small muted" style="margin-bottom:8px">Seneste ændringer på GitHub</h3>` +
        (d.commits || []).map((c) => {
          const dt = c.date ? new Date(c.date).toLocaleString("da-DK", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "";
          return `<div style="display:flex;justify-content:space-between;gap:10px;padding:7px 10px;border-radius:10px;background:rgba(var(--rgb-15-23-42), .55);border:1px solid rgba(148,163,184,.14);margin-bottom:6px;font-size:12.5px"><span><code style="color:var(--tx-7dd3fc)">${escapeHtml(c.sha)}</code> ${escapeHtml(c.message)}</span><span class="muted small" style="white-space:nowrap">${dt}</span></div>`;
        }).join("");
    }
  } catch (err) {
    if (badge) badge.textContent = "Fejl";
    if (info) info.innerHTML = `<div class="alert">${escapeHtml(err.message)}</div>`;
  }
};

window.applySystemUpdate = async () => {
  if (!confirm("Opdatér EV Ledger Server til nyeste version fra GitHub og genstart containeren nu? Alle data og indstillinger bevares.")) return;
  const btn = document.getElementById("btn-upd-apply");
  const info = document.getElementById("upd-info-box");
  if (btn) { btn.disabled = true; btn.textContent = "⏳ Henter og installerer…"; }
  try {
    const res = await api("/api/system/update/apply", { method: "POST" });
    if (info) info.innerHTML = `<div class="alert" style="border-color:rgba(74,222,128,.5);color:var(--tx-bbf7d0)">✅ Opdateret til <code>${escapeHtml(res.commit || "main")}</code>! Genstarter serveren — siden genindlæses automatisk om 6 sekunder…</div>`;
    // A package that could not be installed must be seen: the new version may miss something it needs.
    if (res.warning && info) info.insertAdjacentHTML("beforeend", `<div class="alert" style="margin-top:8px;border-color:rgba(251,191,36,.6)">⚠️ ${escapeHtml(res.warning)}</div>`);
    setTimeout(() => window.location.reload(), res.warning ? 20000 : 6500);
  } catch (err) {
    if (btn) { btn.disabled = false; btn.textContent = "⬇️ Opdatér og genstart nu"; }
    alert(`Opdatering fejlede: ${err.message}`);
  }
};

let evlMap = null;
let evlMapCarLayer = null;
let evlMapChargerLayer = null;
let evlMapTripLayer = null;
let evlMapTripsData = [];
let evlMapVehicles = [];
let evlMapTimer = null;

window.debouncedMapChargers = () => {
  clearTimeout(evlMapTimer);
  evlMapTimer = setTimeout(() => window.reloadMapChargers(), 350);
};

window.clearTripRoute = () => {
  if (evlMapTripLayer) evlMapTripLayer.clearLayers();
};

window.centerMapOnCar = () => {
  const car = evlMapVehicles.find((v) => v.latitude != null && v.longitude != null);
  if (car && evlMap) {
    evlMap.setView([car.latitude, car.longitude], 13);
    window.reloadMapChargers();
  }
};

window.refreshMapAfir = async () => {
  const badge = document.getElementById("map-afir-badge");
  if (badge) badge.textContent = "Opdaterer ladestandere…";
  try {
    await api("/api/map/chargers/refresh", { method: "POST" });
    setTimeout(() => window.reloadMapChargers(), 3000);
  } catch (err) {
    alert(err.message);
  }
};

window.showTripOnMap = (idx) => {
  const t = evlMapTripsData[idx];
  if (!t || !evlMap || !evlMapTripLayer) return;
  evlMapTripLayer.clearLayers();
  const pts = Array.isArray(t.route) && t.route.length >= 2
    ? t.route
    : (t.start_lat != null && t.end_lat != null ? [[t.start_lat, t.start_lon], [t.end_lat, t.end_lon]] : []);
  if (!pts.length) {
    alert("Denne historiske tur har endnu ingen GPS-koordinater (nye køreture logges automatisk med GPS-rute).");
    return;
  }
  const line = L.polyline(pts, { color: "#38bdf8", weight: 4.5, opacity: 0.92 }).addTo(evlMapTripLayer);
  L.circleMarker(pts[0], { radius: 7, color: "#fff", weight: 2, fillColor: "#22c55e", fillOpacity: 1 })
    .bindPopup(`<strong>Start</strong><br>${t.start_label || ""}<br>${t.start_soc != null ? `${Math.round(t.start_soc)} %` : ""}`).addTo(evlMapTripLayer);
  L.circleMarker(pts[pts.length - 1], { radius: 7, color: "#fff", weight: 2, fillColor: "#ef4444", fillOpacity: 1 })
    .bindPopup(`<strong>Slut</strong><br>${t.end_label || ""}<br>${Number(t.distance_km || 0).toFixed(1).replace(".", ",")} km${t.end_soc != null ? ` · ${Math.round(t.end_soc)} %` : ""}`).addTo(evlMapTripLayer);
  evlMap.fitBounds(line.getBounds(), { padding: [36, 36] });
};

window.reloadMapChargers = async () => {
  if (!evlMap || !evlMapChargerLayer) return;
  evlMapChargerLayer.clearLayers();
  const showEl = document.getElementById("map-show-chargers");
  if (showEl && !showEl.checked) return;
  const center = evlMap.getCenter();
  const bounds = evlMap.getBounds();
  const radiusKm = Math.max(3, Math.min(80, Math.round(center.distanceTo(bounds.getNorthEast()) / 1000)));
  const fastOnly = !!document.getElementById("map-fast-only")?.checked;
  const q = (document.getElementById("map-search")?.value || "").trim();
  const badge = document.getElementById("map-afir-badge");
  try {
    const res = await api(`/api/map/chargers?lat=${center.lat.toFixed(5)}&lon=${center.lng.toFixed(5)}&radius_km=${radiusKm}&fast_only=${fastOnly}&q=${encodeURIComponent(q)}&limit=180`);
    const af = res.afir || {};
    if (badge) {
      badge.textContent = af.loading
        ? `Henter ladestandere… (${af.sites || 0} fundet)`
        : `⚡ ${(af.sites || 0).toLocaleString("da-DK")} DK-ladesteder · ${(af.superchargers || 0).toLocaleString("da-DK")} Tesla-ladere`;
    }
    const fmtKr = (v) => Number(v).toFixed(2).replace(".", ",");
    for (const st of (res.stations || [])) {
      const col = st.kind === "supercharger" ? "#e31937" : (st.fast ? "#f97316" : "#16a34a");
      const hasPrice = st.price != null && st.price_source === "station";
      const lbl = !hasPrice ? (st.kind === "supercharger" ? "Tesla" : "?") : (Number(st.price) === 0 ? "Gratis" : fmtKr(st.price));
      const icon = L.divIcon({
        className: "",
        iconSize: [1, 1],
        html: `<div style="transform:translate(-50%,-50%);display:flex;align-items:center;gap:3px;width:max-content;padding:2px 7px 2px 4px;border-radius:999px;background:${col};color:var(--tx-fff);font:700 11px/1.2 system-ui,sans-serif;box-shadow:0 2px 8px rgba(0,0,0,.5);border:1.5px solid #fff;white-space:nowrap">⚡${escapeHtml(lbl)}</div>`,
      });
      const priceHtml = hasPrice
        ? `<div style="font-size:15px;font-weight:800;margin:4px 0">${Number(st.price) === 0 ? "Gratis" : `${fmtKr(st.price)} kr/kWh`}</div>`
          + (st.price_normal != null && st.price_fast != null ? `<div style="font-size:11.5px;opacity:.8">AC ${fmtKr(st.price_normal)} · DC ${fmtKr(st.price_fast)} kr/kWh</div>` : "")
          + (Array.isArray(st.day_range) ? `<div style="font-size:11.5px;opacity:.8">I dag ${fmtKr(st.day_range[0])}–${fmtKr(st.day_range[1])} kr/kWh</div>` : "")
          + (Number(st.start_fee) > 0 ? `<div style="font-size:11.5px;opacity:.8">Startgebyr ${fmtKr(st.start_fee)} kr</div>` : "")
        : `<div style="font-size:13px;font-weight:700;margin:4px 0;opacity:.8">${st.kind === "supercharger" ? "Tesla Supercharger (se pris i app/bil)" : "Pris ikke oplyst i AFIR"}</div>`;
      const plugs = (st.connectors || []).map((c) => `${c.count > 1 ? `${c.count}× ` : ""}${c.type || "Stik"}${c.kw ? ` ${Math.round(c.kw)} kW` : ""}`).slice(0, 4).join(", ");
      const popup = `<div style="font:12.5px/1.35 system-ui,sans-serif;min-width:210px;max-width:260px;color:#0f172a">
        <div style="font-weight:800;font-size:13.5px">${escapeHtml(st.name || st.operator || "Ladested")}</div>
        ${priceHtml}
        <div style="font-size:11.5px;opacity:.8">${[st.operator, st.max_kw ? `${Math.round(st.max_kw)} kW` : null, st.points ? `${st.points} pladser` : null].filter(Boolean).map(escapeHtml).join(" · ")}</div>
        ${plugs ? `<div style="font-size:11px;opacity:.72;margin-top:2px">${escapeHtml(plugs)}</div>` : ""}
        <div style="display:flex;justify-content:space-between;align-items:center;margin-top:8px">
          <span style="font-size:11px;opacity:.7">${st.distance_km != null ? `${Number(st.distance_km).toFixed(1).replace(".", ",")} km` : ""} · ${escapeHtml(st.feed || "")}</span>
          <a href="https://www.google.com/maps/dir/?api=1&destination=${st.latitude},${st.longitude}" target="_blank" rel="noopener" style="padding:4px 10px;border-radius:999px;background:${col};color:var(--tx-fff);font-weight:700;text-decoration:none;font-size:11.5px">Rute</a>
        </div>
      </div>`;
      L.marker([st.latitude, st.longitude], { icon }).bindPopup(popup).addTo(evlMapChargerLayer);
    }
  } catch (err) {
    if (badge) badge.textContent = "Fejl ved ladestandere";
  }
};

window.loadMapTab = async () => {
  const el = document.getElementById("evl-main-map");
  if (!el || typeof L === "undefined") return;
  try {
    const data = await api("/api/map/trips?limit=80");
    evlMapVehicles = data.vehicles || [];
    evlMapTripsData = data.trips || [];
  } catch (_) {}

  const firstCar = evlMapVehicles.find((v) => v.latitude != null && v.longitude != null);
  const startLat = firstCar ? firstCar.latitude : 56.1629;
  const startLon = firstCar ? firstCar.longitude : 10.2039;

  if (!evlMap) {
    evlMap = L.map(el, { zoomControl: true }).setView([startLat, startLon], 12);
    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap · EU AFIR",
      maxZoom: 19,
    }).addTo(evlMap);
    evlMapTripLayer = L.layerGroup().addTo(evlMap);
    evlMapChargerLayer = L.layerGroup().addTo(evlMap);
    evlMapCarLayer = L.layerGroup().addTo(evlMap);
    evlMap.on("moveend", () => window.debouncedMapChargers());
  } else {
    setTimeout(() => evlMap.invalidateSize(), 120);
  }

  // Render live cars
  evlMapCarLayer.clearLayers();
  const carPanel = document.getElementById("map-car-panel");
  if (carPanel) {
    carPanel.innerHTML = evlMapVehicles.map((v) => {
      const hasGps = v.latitude != null && v.longitude != null;
      if (hasGps) {
        const cIcon = L.divIcon({
          className: "",
          iconSize: [1, 1],
          html: `<div style="transform:translate(-50%,-50%);display:flex;align-items:center;gap:5px;padding:5px 10px;border-radius:999px;background:rgba(14,165,233,.95);color:var(--tx-fff);font:700 12px/1 system-ui,sans-serif;box-shadow:0 0 18px rgba(56,189,248,.75);border:2px solid #fff;white-space:nowrap">🚗 ${escapeHtml(v.name || "Bil")} · ${v.soc != null ? `${Math.round(v.soc)}%` : "–"}</div>`,
        });
        L.marker([v.latitude, v.longitude], { icon: cIcon, zIndexOffset: 1000 })
          .bindPopup(`<strong>${escapeHtml(v.name)}</strong><br>Batteri: ${v.soc ?? "–"} % (${v.range_km ? Math.round(v.range_km) : "–"} km)<br>Gear: ${escapeHtml(v.shift_state || "P")}`)
          .addTo(evlMapCarLayer);
        if (Array.isArray(v.active_trip_route) && v.active_trip_route.length >= 2) {
          L.polyline(v.active_trip_route, { color: "#4ade80", weight: 4, dashArray: "6 6" }).addTo(evlMapCarLayer);
        }
      }
      return `<div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
        <div>
          <strong style="font-size:13.5px">🚗 ${escapeHtml(v.name || "Bil")}</strong>
          <div class="muted small">${hasGps ? `${Number(v.latitude).toFixed(4)}, ${Number(v.longitude).toFixed(4)} · Gear ${escapeHtml(v.shift_state || "P")}` : "Afventer GPS-position"}</div>
        </div>
        <div style="text-align:right">
          <strong style="color:var(--tx-4ade80)">${v.soc != null ? `${Math.round(v.soc)} %` : "–"}</strong>
          <div class="muted small">${v.range_km != null ? `${Math.round(v.range_km)} km` : ""}</div>
        </div>
      </div>`;
    }).join("") || `<span class="muted small">Ingen biler fundet.</span>`;
  }

  // Render trips list
  const tList = document.getElementById("map-trips-list");
  if (tList) {
    tList.innerHTML = evlMapTripsData.slice(0, 40).map((t, idx) => {
      const dt = t.started_at ? new Date(t.started_at).toLocaleString("da-DK", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "";
      const hasGps = (Array.isArray(t.route) && t.route.length >= 2) || (t.start_lat != null && t.end_lat != null);
      const socTxt = t.start_soc != null && t.end_soc != null ? `${Math.round(t.start_soc)}% → ${Math.round(t.end_soc)}%` : "";
      return `<button type="button" onclick="showTripOnMap(${idx})" style="text-align:left;padding:8px 10px;border-radius:10px;border:1px solid ${hasGps ? "rgba(56,189,248,.38)" : "rgba(148,163,184,.14)"};background:rgba(var(--rgb-30-41-59), .55);color:var(--tx-e2e8f0);cursor:pointer;display:flex;justify-content:space-between;align-items:center;gap:8px">
        <div>
          <div style="font-size:12px;font-weight:700">${hasGps ? "📍 " : ""}${Number(t.distance_km || 0).toFixed(1).replace(".", ",")} km <span class="muted" style="font-weight:500">· ${dt}</span></div>
          <div class="muted small">${socTxt}${t.outside_temp_c != null ? ` · ${Number(t.outside_temp_c).toFixed(0)} °C` : ""}</div>
        </div>
        <span style="font-size:11px;color:${hasGps ? "#7dd3fc" : "#64748b"}">${hasGps ? "Vis rute →" : "Ingen GPS"}</span>
      </button>`;
    }).join("") || `<span class="muted small">Ingen køreture logget endnu.</span>`;
  }

  setTimeout(() => {
    evlMap.invalidateSize();
    window.reloadMapChargers();
  }, 150);
};

init();

// Redraw the canvas charts when the look changes (toggle or device setting).
function redrawThemedCharts() {
  try { if (pricesData) renderPriceChart(); } catch {}
  try { if (historySummary || document.getElementById("hist-chart")) renderHistoryView(); } catch {}
}
document.addEventListener("evl-theme-change", redrawThemedCharts);
window.matchMedia?.("(prefers-color-scheme: light)").addEventListener?.("change", redrawThemedCharts);


// ------------------------------------------------------------------------------------------------
// Beskeder: EV Ledger's own notifications (Web Push to this device). The service worker lives at
// <BASE_PATH>/sw.js with scope <BASE_PATH>/ and only shows notifications - it caches nothing.
const PUSH_SUPPORTED = "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
const IS_IOS = /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const IS_STANDALONE = window.matchMedia?.("(display-mode: standalone)").matches || navigator.standalone === true;
let pushReg = null;

function pushB64ToBytes(b64) {
  const pad = "=".repeat((4 - (b64.length % 4)) % 4);
  const raw = atob((b64 + pad).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

function pushDeviceLabel() {
  const ua = navigator.userAgent;
  const dev = /iphone/i.test(ua) ? "iPhone" : /ipad/i.test(ua) || (IS_IOS && !/iphone/i.test(ua)) ? "iPad"
    : /android/i.test(ua) ? "Android" : /windows/i.test(ua) ? "Windows" : /mac os/i.test(ua) ? "Mac" : /linux/i.test(ua) ? "Linux" : "Enhed";
  const br = /edg\//i.test(ua) ? "Edge" : /chrome|crios/i.test(ua) ? "Chrome" : /firefox|fxios/i.test(ua) ? "Firefox" : /safari/i.test(ua) ? "Safari" : "";
  return `${dev}${br ? " · " + br : ""}${IS_STANDALONE ? " (app)" : ""}`;
}

async function setupPush() {
  if (!("serviceWorker" in navigator)) return;
  try {
    pushReg = await navigator.serviceWorker.register(`${BASE_PATH}/sw.js`, { scope: `${BASE_PATH}/` });
  } catch (e) {
    console.warn("Service worker kunne ikke registreres", e);
  }
  navigator.serviceWorker.addEventListener("message", (ev) => {
    if (ev.data?.type === "evl-open" && ev.data.url) location.href = ev.data.url;
  });
  handlePushActionFromUrl();
}

// A notification button that could not run in the background opens the app with ?push_action=…;
// we do it here only after the user confirms.
async function handlePushActionFromUrl() {
  const params = new URLSearchParams(location.search);
  const action = params.get("push_action");
  if (!action) return;
  const target = params.get("push_target") || "";
  params.delete("push_action");
  params.delete("push_target");
  const rest = params.toString();
  history.replaceState(null, "", `${location.pathname}${rest ? "?" + rest : ""}${location.hash}`);
  if (action === "open") return;
  if (!confirm("Vil du gøre det, du trykkede på i beskeden?")) return;
  try {
    await api("/api/push/action", { method: "POST", body: JSON.stringify({ action, target }) });
    alert("Klaret.");
  } catch (e) {
    alert(`Det kunne ikke lade sig gøre: ${e.message}`);
  }
}

function pushStatus(text) {
  const el = document.getElementById("push-status");
  if (el) el.textContent = text || "";
}

async function currentPushSubscription() {
  if (!PUSH_SUPPORTED) return null;
  const reg = pushReg || (await navigator.serviceWorker.getRegistration(`${BASE_PATH}/`));
  return reg ? reg.pushManager.getSubscription() : null;
}

async function loadPushSettings(message = null) {
  const iosHint = document.getElementById("push-ios-hint");
  const unsup = document.getElementById("push-unsupported");
  const needsHome = IS_IOS && !IS_STANDALONE;
  iosHint?.classList.toggle("hidden", !needsHome);
  unsup?.classList.toggle("hidden", needsHome || PUSH_SUPPORTED);
  const enableBtn = document.getElementById("btn-push-enable");
  if (enableBtn) enableBtn.disabled = !PUSH_SUPPORTED || needsHome;
  try {
    const [cfg, devices, sub] = await Promise.all([api("/api/push/settings"), api("/api/push/devices"), currentPushSubscription().catch(() => null)]);
    document.querySelectorAll('input[name="push-channel"]').forEach((r) => { r.checked = r.value === cfg.notify_channel; });
    const urlInput = document.getElementById("push-public-url");
    if (urlInput && document.activeElement !== urlInput) urlInput.value = cfg.public_base_url || "";
    const myKey = sub ? await pushEndpointKey(sub.endpoint) : "";
    const known = !!myKey && devices.some((d) => d.key === myKey);
    renderPushDevices(devices, myKey);
    if (message !== null) pushStatus(message);
    else if (known) pushStatus("Beskeder er slået til på denne enhed.");
    else if (PUSH_SUPPORTED && Notification.permission === "denied") pushStatus("Beskeder er blokeret for denne side. Tillad dem i browserens eller telefonens indstillinger.");
    else pushStatus("");
    if (enableBtn) enableBtn.textContent = known ? "Beskeder er slået til ✓" : "Slå beskeder til på denne enhed";
  } catch (e) {
    pushStatus(`Kunne ikke hente indstillinger: ${e.message}`);
  }
}

async function pushEndpointKey(endpoint) {
  try {
    const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(endpoint));
    return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 16);
  } catch (e) { return ""; }
}

function renderPushDevices(devices, myKey = "") {
  const box = document.getElementById("push-devices");
  if (!box) return;
  const when = (iso) => (iso ? new Date(iso).toLocaleString("da-DK", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) : "");
  box.innerHTML = devices.map((d) => `
    <div class="list-item push-device">
      <div><strong>${escapeHtml(d.label)}</strong>${d.key === myKey ? ' <span class="pill">denne enhed</span>' : ""}
        <div class="muted small">Tilføjet ${escapeHtml(when(d.created_at))}${d.last_ok ? ` · sidste besked ${escapeHtml(when(d.last_ok))}` : ""}${d.fail_count ? ` · ${d.fail_count} mislykkede` : ""}</div>
      </div>
      <button type="button" class="btn danger small" data-push-del="${escapeHtml(d.id)}">Fjern</button>
    </div>`).join("") || `<div class="muted small">Ingen enheder endnu.</div>`;
  box.querySelectorAll("[data-push-del]").forEach((b) => {
    b.onclick = async () => {
      b.disabled = true;
      try {
        await api(`/api/push/devices/${encodeURIComponent(b.dataset.pushDel)}`, { method: "DELETE" });
        loadPushSettings("Enheden er fjernet.");
      } catch (e) { loadPushSettings(e.message); }
    };
  });
}

async function enablePush() {
  if (!PUSH_SUPPORTED) return;
  const btn = document.getElementById("btn-push-enable");
  btn.disabled = true;
  let msg = null;
  try {
    const perm = await Notification.requestPermission();
    if (perm !== "granted") {
      msg = "Du skal tillade beskeder for at få dem. Det kan ændres i browserens eller telefonens indstillinger.";
      return;
    }
    const reg = pushReg || (await navigator.serviceWorker.register(`${BASE_PATH}/sw.js`, { scope: `${BASE_PATH}/` }));
    await navigator.serviceWorker.ready;
    const { public_key } = await api("/api/push/vapid-public-key");
    let sub = await reg.pushManager.getSubscription();
    if (!sub) sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: pushB64ToBytes(public_key) });
    await api("/api/push/subscribe", { method: "POST", body: JSON.stringify({ subscription: sub.toJSON(), label: pushDeviceLabel() }) });
    msg = "Beskeder er slået til på denne enhed. Tryk på \"Send test\" for at prøve.";
  } catch (e) {
    msg = `Det lykkedes ikke: ${e.message}`;
  } finally {
    btn.disabled = false;
    loadPushSettings(msg);
  }
}

document.getElementById("btn-push-enable")?.addEventListener("click", enablePush);
document.getElementById("btn-push-test")?.addEventListener("click", async (ev) => {
  const btn = ev.currentTarget;
  btn.disabled = true;
  let msg = null;
  try {
    const r = await api("/api/push/test", { method: "POST" });
    msg = r.ok ? `Testbesked sendt til ${r.accepted} ${r.accepted === 1 ? "enhed" : "enheder"}.` : "Ingen enhed tog imod testbeskeden.";
  } catch (e) {
    msg = e.message;
  } finally {
    btn.disabled = false;
    loadPushSettings(msg);
  }
});
document.querySelectorAll('input[name="push-channel"]').forEach((r) => {
  r.addEventListener("change", async () => {
    if (!r.checked) return;
    try {
      await api("/api/push/settings", { method: "PUT", body: JSON.stringify({ notify_channel: r.value }) });
      pushStatus("Gemt.");
    } catch (e) { pushStatus(e.message); }
  });
});
document.getElementById("btn-push-url-save")?.addEventListener("click", async () => {
  try {
    await api("/api/push/settings", { method: "PUT", body: JSON.stringify({ public_base_url: document.getElementById("push-public-url").value.trim() }) });
    pushStatus("Adressen er gemt.");
  } catch (e) { pushStatus(e.message); }
});

// --- Indstillinger → Sikkerhed: tofaktor-login udefra -----------------------------------------
let _secSetup = null; // { secret, otpauth_uri } mens tofaktor er ved at blive slået til
let _secNewCodes = null; // reservekoder, der lige er lavet (vises kun én gang)

function secQrSvg(text) {
  if (typeof qrcode !== "function") return "";
  const qr = qrcode(0, "M");
  qr.addData(text);
  qr.make();
  return qr.createSvgTag({ cellSize: 5, margin: 3, scalable: true, alt: "QR-kode til godkender-appen" });
}

function secCodesHtml(codes) {
  return `<div class="sec-codes-box mt-sm">
      <p><strong>Dine reservekoder</strong> – gem dem et sikkert sted (fx udskrevet eller i en adgangskode-app). Hver kode kan bruges én gang, hvis du ikke har telefonen. De vises kun nu.</p>
      <div class="sec-codes">${codes.map((c) => `<code>${escapeHtml(c)}</code>`).join("")}</div>
      <div class="form-row mt-sm">
        <button type="button" class="btn ghost" id="sec-codes-copy">📋 Kopiér koderne</button>
        <button type="button" class="btn primary" id="sec-codes-done">Jeg har gemt dem</button>
      </div>
    </div>`;
}

async function loadSecurity() {
  const box = document.getElementById("sec-box");
  if (!box) return;
  let st;
  try {
    st = await api("/api/auth/2fa");
  } catch (err) {
    box.innerHTML = `<div class="error">${escapeHtml(err.message)}</div>`;
    return;
  }
  let html = "";
  if (_secNewCodes) {
    html = `<p class="sec-status on">✅ Tofaktor er slået til</p>` + secCodesHtml(_secNewCodes);
  } else if (st.enabled) {
    html = `<p class="sec-status on">✅ Tofaktor er slået til${st.enabled_at ? ` (siden ${new Date(st.enabled_at).toLocaleDateString("da-DK")})` : ""}</p>
      <p class="muted small">Reservekoder tilbage: <strong>${st.recovery_codes_left}</strong> af 10.${st.recovery_codes_left <= 3 ? " Lav nye, før de slipper op." : ""}</p>
      <details class="sec-details mt-sm"><summary>Lav nye reservekoder</summary>
        <form id="sec-regen-form" class="sec-form">
          <label>Kode fra din godkender-app<input id="sec-regen-code" inputmode="numeric" autocomplete="one-time-code" maxlength="10" placeholder="6 cifre" required /></label>
          <p class="muted small">De gamle reservekoder holder op med at virke.</p>
          <button type="submit" class="btn primary">Lav nye koder</button>
        </form>
      </details>
      <details class="sec-details mt-sm"><summary>Slå tofaktor fra</summary>
        <form id="sec-disable-form" class="sec-form">
          <label>Din adgangskode<input id="sec-dis-pass" type="password" autocomplete="current-password" required /></label>
          <label>Kode fra din godkender-app (eller en reservekode)<input id="sec-dis-code" inputmode="numeric" autocomplete="one-time-code" maxlength="10" placeholder="6 cifre" required /></label>
          <button type="submit" class="btn danger">Slå tofaktor fra</button>
        </form>
      </details>`;
  } else if (_secSetup) {
    const pretty = _secSetup.secret.replace(/(.{4})/g, "$1 ").trim();
    html = `<ol class="sec-steps">
        <li>Hent en godkender-app på din telefon, fx <strong>Google Authenticator</strong> eller <strong>Microsoft Authenticator</strong>.</li>
        <li>Tryk på <strong>+</strong> i appen, og scan QR-koden herunder.</li>
        <li>Skriv den 6-cifrede kode, som appen viser, og tryk <strong>Slå til</strong>.</li>
      </ol>
      <div class="sec-qr">${secQrSvg(_secSetup.otpauth_uri)}</div>
      <p class="muted small">Kan du ikke scanne? Vælg “Indtast nøgle” i appen og skriv:</p>
      <p class="sec-secret"><code>${escapeHtml(pretty)}</code></p>
      <form id="sec-enable-form" class="sec-form">
        <label>Kode fra din godkender-app<input id="sec-en-code" inputmode="numeric" autocomplete="one-time-code" maxlength="10" placeholder="6 cifre" required /></label>
        <div class="form-row">
          <button type="button" class="btn ghost" id="sec-cancel">Annuller</button>
          <button type="submit" class="btn primary">Slå til</button>
        </div>
      </form>`;
  } else {
    html = `<p class="sec-status off">Tofaktor er ikke slået til</p>
      <p class="muted small">Du skal bruge en godkender-app på din telefon (fx Google Authenticator eller Microsoft Authenticator). Det tager et par minutter.</p>
      ${st.require_2fa_external ? `<p class="small sec-warn">Tofaktor kræves for at logge ind udefra. Slå det til her, mens du er hjemme.</p>` : ""}
      <button type="button" class="btn primary mt-sm" id="sec-start">Slå tofaktor til</button>`;
  }
  html += `<div id="sec-err" class="error hidden"></div>`;
  box.innerHTML = html;
  const showErr = (m) => { const e = document.getElementById("sec-err"); e.textContent = m; e.classList.remove("hidden"); };

  document.getElementById("sec-start")?.addEventListener("click", async () => {
    try { _secSetup = await api("/api/auth/2fa/setup", { method: "POST" }); loadSecurity(); } catch (err) { showErr(err.message); }
  });
  document.getElementById("sec-cancel")?.addEventListener("click", () => { _secSetup = null; loadSecurity(); });
  document.getElementById("sec-enable-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/auth/2fa/enable", { method: "POST", body: JSON.stringify({ code: document.getElementById("sec-en-code").value }) });
      _secSetup = null; _secNewCodes = r.recovery_codes; loadSecurity();
    } catch (err) { showErr(err.message); }
  });
  document.getElementById("sec-regen-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/auth/2fa/recovery-codes", { method: "POST", body: JSON.stringify({ code: document.getElementById("sec-regen-code").value }) });
      _secNewCodes = r.recovery_codes; loadSecurity();
    } catch (err) { showErr(err.message); }
  });
  document.getElementById("sec-disable-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      await api("/api/auth/2fa/disable", { method: "POST", body: JSON.stringify({
        password: document.getElementById("sec-dis-pass").value, code: document.getElementById("sec-dis-code").value }) });
      loadSecurity();
    } catch (err) { showErr(err.message); }
  });
  document.getElementById("sec-codes-copy")?.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText((_secNewCodes || []).join("\n")); document.getElementById("sec-codes-copy").textContent = "✓ Kopieret"; } catch { /* ingen udklipsholder */ }
  });
  document.getElementById("sec-codes-done")?.addEventListener("click", () => { _secNewCodes = null; loadSecurity(); });

  renderSecurityAdmin(st);
}

function renderSecurityAdmin(st) {
  const box = document.getElementById("sec-admin-box");
  if (!box || !st.users) return;
  const rows = st.users.map((u) => `<div class="sec-user">
      <span><strong>${escapeHtml(u.display_name || u.username)}</strong> <span class="muted small">${escapeHtml(roleLabel(u.role))}</span></span>
      <span class="pill ${u.enabled ? "green" : ""}">${u.enabled ? "Slået til" : "Ikke slået til"}</span>
      ${u.enabled && !st.external ? `<button type="button" class="btn small danger" data-sec-reset="${escapeHtml(u.id)}">Nulstil</button>` : ""}
    </div>`).join("");
  box.innerHTML = `
    ${st.recommend_require ? `<p class="sec-recommend small">💡 Du har selv tofaktor nu. Vi anbefaler at kræve det for alle, der logger ind udefra.</p>` : ""}
    <label class="sec-toggle">
      <input type="checkbox" id="sec-require" ${st.require_2fa_external ? "checked" : ""} ${!st.enabled && !st.require_2fa_external ? "disabled" : ""} />
      <span><strong>Kræv tofaktor for at logge ind udefra</strong><br />
      <span class="muted small">Brugere uden tofaktor kan så kun logge ind hjemmefra.${!st.enabled ? " Slå først tofaktor til for dig selv." : ""}</span></span>
    </label>
    <div class="sec-users mt-sm">${rows}</div>
    <p class="muted small mt-sm">Har en bruger mistet både telefonen og reservekoderne, kan du nulstille tofaktor her – kun når du er hjemme på eget net. Brugeren slår det så til igen.</p>
    <div id="sec-admin-err" class="error hidden"></div>`;
  const showErr = (m) => { const e = document.getElementById("sec-admin-err"); e.textContent = m; e.classList.remove("hidden"); };
  document.getElementById("sec-require")?.addEventListener("change", async (e) => {
    try {
      await api("/api/auth/2fa/policy", { method: "PUT", body: JSON.stringify({ require_2fa_external: e.target.checked }) });
      loadSecurity();
    } catch (err) { e.target.checked = !e.target.checked; showErr(err.message); }
  });
  box.querySelectorAll("[data-sec-reset]").forEach((b) => b.addEventListener("click", async () => {
    if (!confirm("Nulstil tofaktor for denne bruger? De skal slå det til igen.")) return;
    try { await api(`/api/users/${encodeURIComponent(b.dataset.secReset)}/2fa`, { method: "DELETE" }); loadSecurity(); } catch (err) { showErr(err.message); }
  }));
}
