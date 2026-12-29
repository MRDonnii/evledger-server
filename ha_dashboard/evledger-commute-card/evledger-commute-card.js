/* EV Ledger Commute & Weekly Charging Advisor Card for Home Assistant
 * Version: 1.0.0
 * Talks directly to evledger_server (sensor.<car>_commute_advisor + commute_suggest/commute_route/save_commute services).
 */
(() => {
  const CARD_TAG = "evledger-commute-card";
  const LEAFLET_JS = "/local/evledger-commute-card/leaflet.js";
  const LEAFLET_CSS = "/local/evledger-commute-card/leaflet.css";
  let _leafletPromise = null;

  function loadLeaflet() {
    if (window.L) return Promise.resolve(window.L);
    if (_leafletPromise) return _leafletPromise;
    _leafletPromise = new Promise((resolve, reject) => {
      const s = document.createElement("script");
      s.src = LEAFLET_JS;
      s.async = true;
      s.onload = () => resolve(window.L);
      s.onerror = (e) => reject(e);
      document.head.appendChild(s);
    });
    return _leafletPromise;
  }

  function esc(v) {
    return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }

  class EvLedgerCommuteCard extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this._config = {};
      this._hass = null;
      this._editOpen = false;
      this._map = null;
      this._mapKey = "";
      this._sig = "";
      this._pendingRoute = null;
      this._suggestTimers = {};
      this._armedMode = null;
      this._armTimer = null;
      this._chartData = null;
      this._chartFetchedAt = 0;
      this._chartRes = 15; // 15 min or 60 min
      this._chartHours = 24; // 12, 24, 36
      this._chartHover = -1;
      this._chartBars = [];
    }

    setConfig(config) {
      const entity = config.entity || "sensor.my_ev_commute_advisor";
      this._config = {
        entity,
        mode_entity: config.mode_entity || entity.replace(/^sensor\./, "select.").replace(/_commute_advisor$/, "_charge_mode"),
        title: "Pendler- & Lade-rådgiver",
        ...config,
      };
      this._sig = "";
      this._render();
    }

    set hass(hass) {
      this._hass = hass;
      if (this._editOpen) return; // Don't clobber form while user is typing
      const st = hass?.states?.[this._config.entity];
      const mst = hass?.states?.[this._config.mode_entity];
      const plugId = String(this._config.entity || "").replace(/^sensor\./, "binary_sensor.").replace(/_commute_advisor$/, "_plugged_in");
      const csId = String(this._config.entity || "").replace(/_commute_advisor$/, "_charge_status");
      const pst = hass?.states?.[plugId];
      const cst = hass?.states?.[csId];
      const dataSig = st ? `${st.state}|${st.last_updated}|${pst?.state || ""}|${cst?.state || ""}|${cst?.last_updated || ""}|${st.attributes?.session_target_soc ?? ""}|${JSON.stringify(st.attributes?.skip_expensive_advice || "")}|${st.attributes?.plan_strategy || ""}|${st.attributes?.target_soc ?? ""}|${st.attributes?.bonus_soc ?? ""}|${st.attributes?.priority ?? ""}|${st.attributes?.dry_run ?? ""}|${st.attributes?.min_soc ?? ""}|${st.attributes?.cheap_price_limit ?? ""}|${st.attributes?.one_time_deadline || ""}|${st.attributes?.week_plan_enabled ?? ""}|${JSON.stringify(st.attributes?.safe_option || "")}|${JSON.stringify(st.attributes?.cheapest_option || "")}|${st.attributes?.round_trip_km || ""}` : "missing";
      const modeSig = String(mst?.state || "").toLowerCase();
      if (dataSig !== this._sig) {
        const forceChart = Boolean(this._sig);
        this._sig = dataSig;
        this._modeSig = modeSig;
        if (forceChart) this._chartFetchedAt = 0;
        this._render();
      } else if (modeSig !== this._modeSig) {
        this._modeSig = modeSig;
        this._syncModeButtons();
      }
    }

    /** EV Ledger 2.x: one plan, three buttons and no route adviser. */
    _isV2() {
      const st = this._hass?.states || {};
      const own = st[String(this._config.entity || "").replace(/_commute_advisor$/, "_charge_status")]?.attributes?.server_version;
      const ver = own || st["update.ev_ledger_server_ev_ledger_server_docker"]?.attributes?.installed_version || "";
      return String(ver).startsWith("2.");
    }

    /** The server's own finished sentence about the car, or "". */
    _statusText() {
      const st = this._hass?.states?.[String(this._config.entity || "").replace(/_commute_advisor$/, "_charge_status")];
      return typeof st?.attributes?.status_text === "string" ? st.attributes.status_text.trim() : "";
    }

    _modesV2() {
      const cap = String(this._hass?.states?.[this._config.mode_entity]?.state || "").toLowerCase() === "price_cap";
      return [
        { id: "smart", ico: "⚡", lbl: "Smart", sub: "Følger planen", act: cap ? "Kun under din pris" : "Følger planen nu" },
        { id: "now", ico: "🚀", lbl: "Lad nu", sub: "Starter med det samme", act: "Gælder nu" },
        { id: "off", ico: "⏹️", lbl: "Stop", sub: "Lader ikke", act: "Stoppet" },
      ];
    }

    _activeModeKey() {
      const curMode = String(this._hass?.states?.[this._config.mode_entity]?.state || "").toLowerCase();
      if (this._isV2()) {
        // The select can still say Smart or Lad nu while the charging is stopped or a guest has the charger, so the status comes first.
        if (/Klar til gæst|Gæst lader|gæstens kabel/.test(this._statusText())) return "";
        const status = this._hass?.states?.[String(this._config.entity || "").replace(/_commute_advisor$/, "_charge_status")]?.state;
        if (status === "paused" || curMode === "pause") return "off";
        return curMode === "price_cap" ? "smart" : curMode;
      }
      const a = this._getState()?.attributes || {};
      if (a.one_time_active) return "onetime";
      if (curMode === "smart" && a.week_plan_enabled) return "schedule";
      return curMode;
    }

    _syncModeButtons() {
      const a = this._getState()?.attributes || {};
      const activeKey = this._activeModeKey();
      const otAct = Boolean(a.one_time_active);
      const subs = {
        smart: "Automatisk elpris",
        schedule: a.week_plan_enabled ? "Kalenderskema aktivt" : "Brug kalenderskema",
        onetime: otAct ? `${Math.round(Number(a.one_time_target_soc || 100))} % planlagt` : "Sæt enkelt tur",
        now: "Fuld styrke straks",
        pause: "Sæt på hold",
        off: "Ingen opladning",
      };
      const acts = {};
      if (this._isV2()) this._modesV2().forEach((m) => { subs[m.id] = m.sub; acts[m.id] = m.act; });
      this.shadowRoot?.querySelectorAll(".mode-btn").forEach((btn) => {
        const id = btn.dataset.mode;
        const isAct = activeKey === id;
        const isArm = this._armedMode === id;
        btn.classList.toggle("active", isAct);
        btn.setAttribute("aria-pressed", String(isAct));
        btn.classList.toggle("armed", isArm);
        const subEl = btn.querySelector(".m-sub");
        const armTxt = id === "onetime" ? (otAct ? "Tryk igen for at rette" : "Tryk igen for at vælge") : "Tryk igen for at aktivere";
        if (subEl) subEl.textContent = isArm ? armTxt : (isAct ? (acts[id] || "Aktiv nu") : (subs[id] || ""));
        const existingProg = btn.querySelector(".m-prog");
        if (isArm && !existingProg) {
          const p = document.createElement("span");
          p.className = "m-prog";
          btn.appendChild(p);
        } else if (!isArm && existingProg) {
          existingProg.remove();
        }
      });
    }

    getCardSize() {
      return 7;
    }

    async _callServiceWithResponse(service, service_data) {
      const res = await this._hass.callWS({
        type: "call_service",
        domain: "evledger_server",
        service,
        service_data,
        return_response: true,
      });
      return res?.response || res || {};
    }

    _getState() {
      return this._hass?.states?.[this._config.entity] || null;
    }

    _render() {
      const st = this._getState();
      const a = st?.attributes || {};
      const enabled = !!(a.enabled && a.round_trip_km > 0);
      const cls = st?.state === "wait" ? "wait" : st?.state === "charge_now" ? "warn" : "now";
      const bridgeOpt = a.bridge_option || null;
      const stretchAdv = a.stretch_advice || null;
      const smartTipsHtml = (bridgeOpt || stretchAdv) ? `
        <div style="display:grid;gap:7px;margin:8px 0">
          ${bridgeOpt ? `
            <div style="padding:9px 11px;border-radius:11px;background:rgba(245,158,11,.13);border:1px solid rgba(251,191,36,.42);display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:11.5px;color:#fde68a">
              <span>${esc(bridgeOpt.text)}</span>
              <button type="button" class="pc-chip active" data-plan-target="${bridgeOpt.bridge_target_soc}">🔋 Lad kun til ${bridgeOpt.bridge_target_soc} %</button>
            </div>
          ` : ""}
          ${stretchAdv ? `
            <div style="padding:9px 11px;border-radius:11px;background:${stretchAdv.recommended ? "rgba(34,197,94,.12)" : "rgba(56,189,248,.1)"};border:1px solid ${stretchAdv.recommended ? "rgba(74,222,128,.35)" : "rgba(148,163,184,.25)"};display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;font-size:11.5px;color:${stretchAdv.recommended ? "#bbf7d0" : "#cbd5e1"}">
              <span>${esc(stretchAdv.text)}</span>
              ${stretchAdv.recommended && Math.round(Number(a.target_soc || 80)) !== stretchAdv.suggested_soc ? `<button type="button" class="pc-chip active" data-plan-target="${stretchAdv.suggested_soc}">🔋 Sæt til ${stretchAdv.suggested_soc} %</button>` : ""}
            </div>
          ` : ""}
        </div>
      ` : "";
      const safeOpt = a.safe_option || null;
      const cheapOpt = a.cheapest_option || null;

      const tiersHtml = (safeOpt && cheapOpt) ? `
        <div class="tier-grid">
          <div class="tier-card safe">
            <div class="tier-top">
              <span class="badge safe">🛡️ Tryg ladning (≥ ${safeOpt.comfort_soc} % buffer)</span>
              <strong>${safeOpt.price != null ? `${Number(safeOpt.price).toFixed(2).replace(".", ",")} kr/kWh` : "Pris ej ude"}</strong>
            </div>
            <div class="tier-main">${esc(safeOpt.day_name)}${safeOpt.hour ? ` kl. ${esc(safeOpt.hour)}` : ""}${safeOpt.est_cost_dkk != null ? ` · <span style="color:#7dd3fc">≈ ${Math.round(safeOpt.est_cost_dkk)} kr</span>` : ""}</div>
            <div class="muted xs">
              Batteri efter turen: ca. <strong>${Math.round(safeOpt.soc_after)} %</strong>${safeOpt.charge_kwh ? ` (mangler ~${String(safeOpt.charge_kwh).replace(".", ",")} kWh op til ${safeOpt.target_soc || 100} %)` : ""}
              ${safeOpt.same_as_cheapest
                ? " · Samme dag som absolut billigst!"
                : (safeOpt.extra_cost_vs_cheapest_dkk >= 1
                    ? ` · Kun ca. ${Math.round(safeOpt.extra_cost_vs_cheapest_dkk)} kr dyrere end billigst`
                    : " · Næsten samme pris som billigst")}
            </div>
          </div>
          <div class="tier-card cheapest">
            <div class="tier-top">
              <span class="badge cheapest">⭐ Absolut billigst (≥ ${cheapOpt.min_soc} % reserve)</span>
              <strong>${cheapOpt.price != null ? `${Number(cheapOpt.price).toFixed(2).replace(".", ",")} kr/kWh` : "Pris ej ude"}</strong>
            </div>
            <div class="tier-main">${esc(cheapOpt.day_name)}${cheapOpt.hour ? ` kl. ${esc(cheapOpt.hour)}` : ""}${cheapOpt.est_cost_dkk != null ? ` · <span style="color:#86efac">≈ ${Math.round(cheapOpt.est_cost_dkk)} kr</span>` : ""}</div>
            <div class="muted xs">
              Batteri efter turen: ca. <strong>${Math.round(cheapOpt.soc_after)} %</strong>${cheapOpt.charge_kwh ? ` (mangler ~${String(cheapOpt.charge_kwh).replace(".", ",")} kWh op til ${cheapOpt.target_soc || 100} %)` : ""}
              ${cheapOpt.savings_vs_today_dkk >= 2 ? ` · Sparer ca. <strong>${Math.round(cheapOpt.savings_vs_today_dkk)} kr</strong> ift. i dag` : " · Laveste pris i dit vindue"}
            </div>
          </div>
        </div>
      ` : "";

      const daysHtml = (a.days || []).map((d) => {
        const isBest = cheapOpt && d.date === cheapOpt.date && d.best_price != null;
        const isSafe = safeOpt && d.date === safeOpt.date && d.best_price != null;
        const socCol = d.below_reserve ? "#f87171" : (d.below_comfort ? "#facc15" : "#4ade80");
        const w = d.weather;
        const weatherLine = w
          ? `<div class="day-w" title="${esc(w.label)} · Morgen ${w.temp_morning}°C / Eftermiddag ${w.temp_afternoon}°C · Vind ${w.wind_ms} m/s · Nedbør ${w.precip_mm} mm">${w.icon} ${Math.round(w.temp_morning)}°/${Math.round(w.temp_max)}° · ${Math.round(w.wind_ms)}m/s</div>`
          : "";
        const preheatPill = d.is_commute && d.preheat_kwh > 0
          ? `<div class="preheat-pill">🔥 +${String(d.preheat_kwh).replace(".", ",")} kWh varme</div>`
          : "";
        const badgeHtml = isBest && isSafe
          ? `<span class="day-badge best">⭐ Tryg &amp; billigst</span>`
          : `${isBest ? `<span class="day-badge best">⭐ Billigst</span>` : ""}${isSafe ? `<span class="day-badge safe">🛡️ Tryg</span>` : ""}`;
        return `
          <div class="day-card ${isBest ? "best" : ""} ${isSafe && !isBest ? "safe-pick" : ""} ${d.below_reserve ? "low" : ""}">
            <div class="day-name">${esc(d.day_name)}</div>
            ${weatherLine}
            <div class="day-soc" style="color:${socCol}">${a.planned_charge_applied ? "≈ " : ""}${Math.round(d.soc_end)} %</div>
            <div class="muted xxs">${d.is_commute ? `−${d.km} km · ${String(d.kwh_day).replace(".", ",")} kWh` : "Ingen pendling"}</div>
            ${preheatPill}
            <div class="day-price">${d.best_price != null ? `${Number(d.best_price).toFixed(2).replace(".", ",")} kr · ${esc(d.best_hour)}` : "Pris ej ude"}</div>
            ${d.est_charge_cost_dkk != null ? `<div class="day-cost">≈ ${Math.round(d.est_charge_cost_dkk)} kr <span>(${String(d.charge_kwh).replace(".", ",")} kWh)</span></div>` : ""}
            ${badgeHtml}
            ${d.below_reserve ? `<span class="day-badge low">Lad før</span>` : ""}
          </div>
        `;
      }).join("");

      const actualRows = (a.recent_actual_days || []).map((r) => `
        <div class="actual-row">
          <span><strong>${esc(String(r.date || "").slice(5))}</strong> · ${r.km} km (${r.trips}t)</span>
          <span>${r.kwh > 0 ? `<strong style="color:#4ade80">${Number(r.kwh).toFixed(1).replace(".", ",")} kWh</strong>` : "–"}${r.wh_per_km ? ` · ${r.wh_per_km} Wh/km` : ""}${r.avg_temp_c != null ? ` · ${r.avg_temp_c}°C` : ""}</span>
        </div>
      `).join("") || `<div class="muted xs">Ingen nylige køreture fundet endnu.</div>`;

      if (this._editOpen && !Array.isArray(this._editProfiles)) {
        const rawProfs = Array.isArray(a.profiles) && a.profiles.length ? a.profiles : [{
          id: "p1",
          name: a.dest_label ? String(a.dest_label).slice(0, 26) : "Skema 1",
          dest_address: a.dest_address || a.dest_label || "",
          dest_label: a.dest_label || a.dest_address || "",
          dest_lat: a.dest_lat ?? null,
          dest_lon: a.dest_lon ?? null,
          route_coords: a.route_coords || [],
          duration_min: a.duration_min ?? null,
          round_trip_km: a.round_trip_km || 0,
          days: a.commute_days || [0, 1, 2, 3, 4],
          weeks: "all",
        }];
        this._editProfiles = rawProfs.map((p) => ({ ...p, days: [...(p.days || [0, 1, 2, 3, 4])] }));
        this._editProfIdx = 0;
        this._editRotMode = a.rotation_mode || "auto_week";
      }
      const editProfs = this._editProfiles || [];
      const editIdx = Math.max(0, Math.min(this._editProfIdx || 0, Math.max(0, editProfs.length - 1)));
      const curProf = editProfs[editIdx] || {};
      const activeDays = new Set((curProf.days || a.commute_days || [0, 1, 2, 3, 4]).map(Number));
      const dayLabels = ["Man", "Tir", "Ons", "Tor", "Fre", "Lør", "Søn"];
      const dayPills = dayLabels.map((lbl, idx) =>
        `<button type="button" class="day-pill ${activeDays.has(idx) ? "active" : ""}" data-day="${idx}">${lbl}</button>`
      ).join("");

      const editPanel = this._editOpen ? `
        <div class="edit-box">
          <div style="padding:8px 10px;border-radius:10px;background:rgba(15,23,42,.6);border:1px solid rgba(148,163,184,.18);display:grid;gap:8px;margin-bottom:8px">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap">
              <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center">
                ${editProfs.map((p, i) => {
                  const wk = p.weeks === "odd" ? " (ulige)" : (p.weeks === "even" ? " (lige)" : "");
                  return `<button type="button" class="pc-chip ${i === editIdx ? "active" : ""}" data-ep-idx="${i}">📍 ${esc(p.name || `Skema ${i + 1}`)}${wk}</button>`;
                }).join("")}
                ${editProfs.length < 4 ? `<button type="button" class="pc-chip active" id="btn-ep-add">+ Tilføj skema 2</button>` : ""}
                ${editProfs.length > 1 ? `<button type="button" class="pc-chip" style="border-color:rgba(248,113,113,.45);color:#fca5a5" id="btn-ep-del">✕ Slet</button>` : ""}
              </div>
              <select id="in-rot-mode" style="padding:4px 7px;border-radius:7px;border:1px solid rgba(148,163,184,.28);background:rgba(15,23,42,.85);color:#e2e8f0;font-size:11px">
                <option value="auto_week" ${this._editRotMode === "auto_week" ? "selected" : ""}>🔄 Skift automatisk (lige/ulige uger)</option>
                <option value="manual" ${this._editRotMode === "manual" ? "selected" : ""}>👆 Skift manuelt</option>
              </select>
            </div>
            <div class="edit-row">
              <label class="grow">Navn på skema<input id="in-prof-name" value="${esc(curProf.name || `Skema ${editIdx + 1}`)}" placeholder="fx Direkte på arbejde eller Pendlerplads" /></label>
              <label>Hvilke uger?
                <select id="in-prof-weeks" style="padding:7px 9px;border-radius:9px;border:1px solid rgba(148,163,184,.25);background:rgba(15,23,42,.85);color:#f1f5f9;font-size:12.5px">
                  <option value="all" ${(curProf.weeks || "all") === "all" ? "selected" : ""}>Alle uger</option>
                  <option value="odd" ${curProf.weeks === "odd" ? "selected" : ""}>Ulige uger (1, 3, 5…)</option>
                  <option value="even" ${curProf.weeks === "even" ? "selected" : ""}>Lige uger (2, 4, 6…)</option>
                </select>
              </label>
            </div>
          </div>
          <div class="edit-row">
            <label class="grow">Hjemmeadresse
              <div class="ac-wrap">
                <input id="in-home" value="${esc(a.home_address || a.home_label || "")}" placeholder="fx Hovedgaden 12, 8000 Aarhus" autocomplete="off" />
                <div id="ac-home" class="ac-list" hidden></div>
              </div>
            </label>
            <label class="grow">Destination (adresse eller stednavn)
              <div class="ac-wrap">
                <input id="in-dest" value="${esc(curProf.dest_address || curProf.dest_label || "")}" placeholder="fx Aarhus Universitetshospital" autocomplete="off" />
                <div id="ac-dest" class="ac-list" hidden></div>
              </div>
            </label>
          </div>
          <div class="edit-row">
            <label>Tur/retur (km)<input id="in-km" type="number" step="0.5" min="1" max="500" value="${esc(curProf.round_trip_km || "")}" /></label>
            <label>Basis Wh/km (18 °C)<input id="in-wh" type="number" step="5" min="110" max="320" value="${esc(a.base_wh_per_km || 175)}" /></label>
            <label>Tryg buffer (%)<input id="in-comfort" type="number" step="5" min="25" max="60" value="${esc(a.comfort_soc || 35)}" /></label>
          </div>
          <div class="edit-row" style="align-items:center;justify-content:space-between">
            <label class="chk"><input type="checkbox" id="in-preheat" ${a.preheat_enabled !== false ? "checked" : ""} /> 🔥 Medregn forvarmning på kolde dage (&lt; 7 °C)</label>
            <label class="chk"><input type="checkbox" id="in-enabled" ${a.enabled !== false ? "checked" : ""} /> Aktiv</label>
          </div>
          <div class="day-pills">${dayPills}</div>
          <div class="edit-actions">
            <button type="button" class="btn ghost" id="btn-calc">🔍 Beregn rute</button>
            <button type="button" class="btn primary" id="btn-save">💾 Gem i EV Ledger</button>
            <button type="button" class="btn ghost" id="btn-cancel">Luk</button>
          </div>
          <div id="edit-msg" class="muted xs" style="margin-top:6px"></div>
        </div>
      ` : "";

      const hasCoords = Array.isArray(a.route_coords) && a.route_coords.length >= 2;
      const mapKey = hasCoords ? `${a.home_lat},${a.home_lon}|${a.dest_lat},${a.dest_lon}|${a.route_coords.length}` : "";
      const layout = this._config.layout || "full";
      const showTopBar = layout === "full" || layout === "compact";
      const showDetails = (layout === "full" || layout === "details") && !this._isV2();
      const plugId = String(this._config.entity || "").replace(/^sensor\./, "binary_sensor.").replace(/_commute_advisor$/, "_plugged_in");
      const csId = String(this._config.entity || "").replace(/_commute_advisor$/, "_charge_status");
      const pst = this._hass?.states?.[plugId];
      const cst = this._hass?.states?.[csId];
      const csVal = String(cst?.state || "").toLowerCase();
      const isPlugged = Boolean(
        pst?.state === "on"
        || ["charging", "charging_now", "solar_charging", "emergency_min_soc", "cheap_price_override", "starting", "scheduled_charging"].includes(csVal)
      );

      const prevH = this.offsetHeight;
      if (prevH > 0) this.style.minHeight = `${prevH}px`;
      this.shadowRoot.innerHTML = `
        <link rel="stylesheet" href="${LEAFLET_CSS}" />
        <style>
          :host { display: block; font-family: var(--paper-font-body1_-_font-family, system-ui, -apple-system, sans-serif); color: #e2e8f0; }
          ha-card { background: rgba(15, 23, 42, 0.82); border: 1px solid rgba(148, 163, 184, 0.16); border-radius: 18px; padding: 12px 8px; backdrop-filter: blur(12px); }
          .head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
          .head h2 { margin: 0; font-size: 16px; font-weight: 700; color: #f8fafc; }
          .muted { color: #94a3b8; }
          .xs { font-size: 11.5px; }
          .xxs { font-size: 10.5px; }
          .btn { border: 1px solid rgba(148, 163, 184, 0.25); background: rgba(30, 41, 59, 0.7); color: #f1f5f9; border-radius: 10px; padding: 6px 11px; font-size: 12px; font-weight: 600; cursor: pointer; }
          .btn:hover { background: rgba(51, 65, 85, 0.9); }
          .btn.primary { background: linear-gradient(135deg, #0ea5e9, #22c55e); border-color: transparent; color: #052e16; }
          .headline { margin-top: 10px; padding: 10px 13px; border-radius: 12px; font-size: 13px; line-height: 1.4; border: 1px solid rgba(56, 189, 248, 0.35); background: rgba(56, 189, 248, 0.10); }
          .headline.warn { border-color: rgba(248, 113, 113, 0.5); background: rgba(239, 68, 68, 0.14); color: #fecaca; }
          .headline.wait { border-color: rgba(74, 222, 128, 0.4); background: rgba(34, 197, 94, 0.11); }
          .tier-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: 10px; margin-top: 10px; }
          .tier-card { padding: 11px 13px; border-radius: 12px; border: 1px solid rgba(148, 163, 184, 0.18); background: rgba(15, 23, 42, 0.55); }
          .tier-card.safe { border-color: rgba(56, 189, 248, 0.45); background: rgba(56, 189, 248, 0.08); }
          .tier-card.cheapest { border-color: rgba(74, 222, 128, 0.45); background: rgba(74, 222, 128, 0.08); }
          .tier-top { display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 12px; }
          .badge { font-weight: 700; font-size: 11px; padding: 2px 8px; border-radius: 999px; }
          .badge.safe { background: rgba(56, 189, 248, 0.22); color: #7dd3fc; }
          .badge.cheapest { background: rgba(74, 222, 128, 0.22); color: #86efac; }
          .tier-main { font-size: 16px; font-weight: 700; margin: 5px 0 3px; color: #f8fafc; }
          .map-grid { display: grid; grid-template-columns: minmax(260px, 1.25fr) minmax(240px, 1fr); gap: 12px; margin-top: 12px; }
          @media (max-width: 720px) { .map-grid { grid-template-columns: 1fr; } }
          .map-box { height: 245px; border-radius: 12px; overflow: hidden; border: 1px solid rgba(148, 163, 184, 0.2); background: #0b1220; }
          .compare-box { display: flex; flex-direction: column; gap: 8px; background: rgba(15, 23, 42, 0.5); border: 1px solid rgba(148, 163, 184, 0.14); border-radius: 12px; padding: 11px; }
          .kpi-pair { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
          .kpi { background: rgba(30, 41, 59, 0.55); border-radius: 10px; padding: 8px 10px; }
          .kpi span { display: block; font-size: 10.5px; color: #94a3b8; }
          .kpi strong { font-size: 16px; }
          .actual-list { display: flex; flex-direction: column; gap: 4px; max-height: 120px; overflow-y: auto; font-size: 11.5px; }
          .actual-row { display: flex; justify-content: space-between; gap: 8px; padding: 3px 0; border-bottom: 1px solid rgba(148, 163, 184, 0.08); }
          .days-grid { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 8px; margin-top: 12px; }
          @media (max-width: 780px) { .days-grid { grid-template-columns: repeat(auto-fit, minmax(110px, 1fr)); } }
          .day-card { background: rgba(15, 23, 42, 0.55); border: 1px solid rgba(148, 163, 184, 0.16); border-radius: 11px; padding: 8px 6px; text-align: center; display: flex; flex-direction: column; align-items: center; gap: 2px; }
          .day-card.best { border-color: rgba(74, 222, 128, 0.65); background: rgba(34, 197, 94, 0.10); }
          .day-card.safe-pick { border-color: rgba(56, 189, 248, 0.55); }
          .day-card.low { border-color: rgba(248, 113, 113, 0.55); }
          .day-name { font-size: 11.5px; font-weight: 700; color: #e2e8f0; }
          .day-w { font-size: 10px; color: #cbd5e1; white-space: nowrap; }
          .day-soc { font-size: 16px; font-weight: 800; margin-top: 2px; }
          .day-price { font-size: 10.5px; color: #cbd5e1; margin-top: 2px; }
          .day-cost { font-size: 11.5px; font-weight: 700; color: #f8fafc; margin-top: 2px; }
          .day-cost span { font-size: 10px; font-weight: 400; color: #94a3b8; }
          .preheat-pill { font-size: 9.5px; font-weight: 600; padding: 1px 6px; border-radius: 999px; background: rgba(251, 146, 60, 0.18); color: #fdba74; }
          .day-badge { margin-top: 3px; font-size: 9.5px; font-weight: 700; padding: 1px 6px; border-radius: 999px; }
          .day-badge.best { background: rgba(74, 222, 128, 0.22); color: #86efac; }
          .day-badge.safe { background: rgba(56, 189, 248, 0.22); color: #7dd3fc; }
          .day-badge.low { background: rgba(239, 68, 68, 0.25); color: #fca5a5; }
          .edit-box { margin-top: 12px; padding: 12px; border-radius: 12px; background: rgba(15, 23, 42, 0.8); border: 1px solid rgba(56, 189, 248, 0.35); display: flex; flex-direction: column; gap: 10px; }
          .edit-row { display: flex; flex-wrap: wrap; gap: 10px; }
          .edit-row label { display: flex; flex-direction: column; gap: 4px; font-size: 11.5px; color: #cbd5e1; flex: 1; min-width: 120px; }
          .edit-row label.grow { flex: 1 1 220px; }
          .edit-row input[type="text"], .edit-row input[type="number"], .edit-row input:not([type]) { background: rgba(30, 41, 59, 0.9); border: 1px solid rgba(148, 163, 184, 0.28); border-radius: 8px; color: #f8fafc; padding: 7px 9px; font-size: 12.5px; width: 100%; box-sizing: border-box; }
          .chk { flex-direction: row !important; align-items: center; gap: 6px !important; flex: 0 1 auto !important; }
          .ac-wrap { position: relative; }
          .ac-list { position: absolute; left: 0; right: 0; top: calc(100% + 4px); z-index: 999; background: #0f172a; border: 1px solid rgba(56, 189, 248, 0.45); border-radius: 10px; overflow: hidden; box-shadow: 0 10px 26px rgba(0,0,0,0.5); }
          .ac-opt { padding: 8px 10px; cursor: pointer; border-bottom: 1px solid rgba(148, 163, 184, 0.1); font-size: 12px; }
          .ac-opt:hover { background: rgba(56, 189, 248, 0.16); }
          .ac-opt strong { display: block; color: #f8fafc; }
          .ac-opt span { font-size: 10.5px; color: #94a3b8; }
          .day-pills { display: flex; gap: 6px; flex-wrap: wrap; }
          .day-pill { border: 1px solid rgba(148, 163, 184, 0.25); background: rgba(30, 41, 59, 0.6); color: #94a3b8; border-radius: 8px; padding: 4px 10px; font-size: 11.5px; font-weight: 600; cursor: pointer; }
          .day-pill.active { background: rgba(56, 189, 248, 0.22); border-color: rgba(56, 189, 248, 0.6); color: #e0f2fe; }
          .edit-actions { display: flex; gap: 8px; flex-wrap: wrap; }
          .mode-bar { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 8px; margin-top: 12px; }
          @media (max-width: 820px) { .mode-bar { grid-template-columns: repeat(3, minmax(0, 1fr)); } }
          @media (max-width: 480px) { .mode-bar { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
          .mode-bar.three { grid-template-columns: repeat(3, minmax(0, 1fr)); }
          .mode-btn { position: relative; overflow: hidden; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 3px; padding: 11px 8px; border-radius: 12px; border: 1px solid rgba(148, 163, 184, 0.22); background: rgba(30, 41, 59, 0.65); color: #e2e8f0; cursor: pointer; transition: transform .15s, border-color .2s, background .2s; }
          .mode-btn:hover { background: rgba(51, 65, 85, 0.85); transform: translateY(-1px); }
          .mode-btn .m-ico { font-size: 18px; line-height: 1; }
          .mode-btn .m-lbl { font-size: 12px; font-weight: 700; }
          .mode-btn .m-sub { font-size: 10px; color: #94a3b8; }
          .mode-btn.active { border-color: rgba(74, 222, 128, 0.8); background: linear-gradient(135deg, rgba(34, 197, 94, 0.24), rgba(14, 165, 233, 0.16)); color: #f0fdf4; box-shadow: 0 0 18px rgba(34, 197, 94, 0.22); }
          .mode-btn.active .m-sub { color: #86efac; }
          .mode-btn.armed { border-color: #38bdf8; background: rgba(14, 165, 233, 0.24); animation: evlPulse 1s infinite; }
          .mode-btn.armed .m-sub { color: #bae6fd; font-weight: 700; }
          .mode-btn .m-prog { position: absolute; left: 0; bottom: 0; height: 3px; width: 100%; background: #38bdf8; transform-origin: left; animation: evlShrink 5s linear forwards; }
          @keyframes evlPulse { 0%,100% { box-shadow: 0 0 0 0 rgba(56,189,248,0.55); } 50% { box-shadow: 0 0 0 6px rgba(56,189,248,0); } }
          @keyframes evlShrink { from { transform: scaleX(1); } to { transform: scaleX(0); } }
          .pc-wrap { margin-top: 12px; padding: 10px 6px; border-radius: 14px; background: rgba(15, 23, 42, 0.58); border: 1px solid rgba(148, 163, 184, 0.16); }
          .pc-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
          .pc-title { font-size: 13px; font-weight: 700; color: #f8fafc; }
          .pc-ctrls { display: flex; gap: 5px; flex-wrap: wrap; align-items: center; }
          .pc-chip { border: 1px solid rgba(148, 163, 184, 0.22); background: rgba(30, 41, 59, 0.6); color: #94a3b8; border-radius: 7px; padding: 3px 8px; font-size: 10.5px; font-weight: 600; cursor: pointer; }
          .pc-chip.active { background: rgba(56, 189, 248, 0.22); border-color: rgba(56, 189, 248, 0.65); color: #e0f2fe; }
          .pc-kpis { display: flex; gap: 14px; flex-wrap: wrap; font-size: 11px; color: #94a3b8; margin-bottom: 8px; }
          .pc-kpis b { color: #f1f5f9; }
          .pc-canvas-box { position: relative; width: 100%; height: 185px; }
          .pc-canvas-box canvas { width: 100%; height: 100%; display: block; cursor: crosshair; }
          .pc-tip { position: absolute; pointer-events: none; z-index: 20; background: rgba(15, 23, 42, 0.96); border: 1px solid rgba(56, 189, 248, 0.5); border-radius: 9px; padding: 6px 9px; font-size: 11px; color: #f8fafc; box-shadow: 0 8px 20px rgba(0,0,0,0.45); white-space: nowrap; }
          .gsec { margin-top: 12px; padding: 12px 14px; border-radius: 14px; background: rgba(15, 23, 42, 0.55); border: 1px solid rgba(148, 163, 184, 0.16); display: grid; gap: 10px; }
          .gsec-title { font-size: 13px; font-weight: 800; color: #f8fafc; }
          .gsec-desc { font-size: 11.5px; color: #94a3b8; line-height: 1.4; margin-top: 2px; }
          .strat-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
          @media (max-width: 720px) { .strat-grid { grid-template-columns: 1fr; } }
          .strat-card { text-align: left; padding: 10px 12px; border-radius: 12px; border: 1px solid rgba(148, 163, 184, 0.22); background: rgba(30, 41, 59, 0.55); color: #e2e8f0; cursor: pointer; display: flex; flex-direction: column; gap: 4px; transition: border-color .15s, background .15s; }
          .strat-card:hover { border-color: rgba(56, 189, 248, 0.55); }
          .strat-card.active { border-color: rgba(74, 222, 128, 0.8); background: linear-gradient(135deg, rgba(34, 197, 94, 0.16), rgba(14, 165, 233, 0.12)); }
          .strat-top { display: flex; justify-content: space-between; align-items: center; font-size: 12.5px; font-weight: 750; }
          .strat-badge { font-size: 10px; padding: 1px 6px; border-radius: 999px; background: rgba(74, 222, 128, 0.22); color: #86efac; }
          .strat-desc { font-size: 11px; color: #94a3b8; line-height: 1.38; }
          .strat-card.active .strat-desc { color: #cbd5e1; }
          .rule-box { padding: 10px 11px; border-radius: 11px; background: rgba(30, 41, 59, 0.52); border: 1px solid rgba(148, 163, 184, 0.16); display: grid; gap: 6px; }
          .rule-head { display: flex; justify-content: space-between; align-items: center; font-size: 12px; font-weight: 700; color: #f1f5f9; }
          .rule-help { font-size: 11px; color: #94a3b8; line-height: 1.38; }
        </style>
        <ha-card style="${layout === "compact" ? "background:transparent;border:0;padding:4px 0 6px 0;backdrop-filter:none" : ""}">
          ${showDetails ? `<div class="head">
            <div>
              <h2>🧭 ${esc(this._config.title)}${enabled ? ` (${a.round_trip_km} km/dag · ~${String(a.kwh_per_day).replace(".", ",")} kWh${a.duration_min ? ` · ${a.duration_min} min` : ""})` : ""}</h2>
              <div class="muted xs">
                ${enabled
                  ? `${a.dest_label ? `${esc(a.dest_label)} · ` : ""}Kan vente op til <strong>${a.can_wait_days} dage</strong> (reserve rammes: ${esc(a.must_charge_day)})`
                  : "Indtast arbejdsadresse eller stednavn (fx Randers Sygehus) for 7-dages vejr- og ladeprognose."}
              </div>
            </div>
            <button type="button" class="btn" id="btn-toggle-edit">${this._editOpen ? "✕ Luk" : "⚙️ Redigér rute"}</button>
          </div>` : ""}
          ${showTopBar && isPlugged ? (() => {
            const activeKey = this._activeModeKey();
            const otAct = Boolean(a.one_time_active);
            const v2 = this._isV2();
            const modes = v2 ? this._modesV2() : [
              { id: "smart", ico: "⚡", lbl: "Smart (billigst)", sub: "Automatisk elpris" },
              { id: "schedule", ico: "📅", lbl: "Skema", sub: a.week_plan_enabled ? "Kalenderskema aktivt" : "Brug kalenderskema" },
              { id: "onetime", ico: "🗺️", lbl: "Engangstur", sub: otAct ? `${Math.round(Number(a.one_time_target_soc || 100))} % planlagt` : "Sæt enkelt tur" },
              { id: "now", ico: "🚀", lbl: "Lad nu", sub: "Fuld styrke straks" },
              { id: "pause", ico: "⏸️", lbl: "Pause", sub: "Sæt på hold" },
              { id: "off", ico: "⏹️", lbl: "Fra", sub: "Ingen opladning" },
            ];
            const defOt = (() => {
              const d = new Date(Date.now() + 86400000);
              d.setHours(8, 0, 0, 0);
              return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
            })();
            const drawer = v2 ? "" : `<div id="top-ot-drawer" ${this._topOtOpen ? "" : "hidden"} style="margin-top:8px;padding:10px 12px;border-radius:12px;background:rgba(30,41,59,.85);border:1px solid rgba(167,139,250,.45);display:${this._topOtOpen ? "flex" : "none"};justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
              <div style="font-size:12px;color:#e9d5ff"><strong>🗺️ Engangstur</strong> <span class="muted xxs">(overtrumfer ugeplanen og nulstilles automatisk bagefter)</span></div>
              ${otAct ? `
                <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
                  <span style="font-size:12px;color:#e9d5ff"><strong>${esc(a.active_schedule_label || a.one_time_deadline)}</strong></span>
                  <button type="button" class="pc-chip" style="border-color:rgba(248,113,113,.5);color:#fca5a5" id="top-ot-cancel">✕ Annullér</button>
                  <button type="button" class="pc-chip" id="top-ot-close">Luk</button>
                </div>
              ` : `
                <div style="display:flex;gap:6px;align-items:center;flex-wrap:wrap">
                  <input type="datetime-local" id="top-ot-dt" value="${defOt}" style="padding:4px 7px;border-radius:8px;border:1px solid rgba(148,163,184,.28);background:rgba(15,23,42,.85);color:#e2e8f0;font-size:12px" />
                  <select id="top-ot-soc" style="padding:4px 7px;border-radius:8px;border:1px solid rgba(148,163,184,.28);background:rgba(15,23,42,.85);color:#e2e8f0;font-size:12px">
                    <option value="80">80 %</option><option value="90">90 %</option><option value="100" selected>100 %</option>
                  </select>
                  <button type="button" class="pc-chip active" id="top-ot-save">🚀 Bekræft</button>
                  <button type="button" class="pc-chip" id="top-ot-close">Luk</button>
                </div>
              `}
            </div>`;
            return `<div class="mode-bar${v2 ? " three" : ""}">${modes.map((m) => {
              const isAct = activeKey === m.id;
              const isArm = this._armedMode === m.id;
              const armTxt = m.id === "onetime" ? (otAct ? "Tryk igen for at rette" : "Tryk igen for at vælge") : "Tryk igen for at aktivere";
              return `<button type="button" class="mode-btn ${isAct ? "active" : ""} ${isArm ? "armed" : ""}" data-mode="${m.id}" aria-pressed="${isAct}">
                <span class="m-ico">${m.ico}</span>
                <span class="m-lbl">${m.lbl}</span>
                <span class="m-sub">${isArm ? armTxt : (isAct ? (m.act || "Aktiv nu") : m.sub)}</span>
                ${isArm ? `<span class="m-prog"></span>` : ""}
              </button>`;
            }).join("")}</div>${drawer}`;
          })() : ""}
          ${showTopBar && enabled && !this._isV2() ? (() => {
            const stratNow = a.plan_strategy || "daily";
            const rdyStr = String(a.ready_by || "06:15").slice(0, 5);
            const todayKey = new Date().toISOString().slice(0, 10);
            const dismissed = localStorage.getItem("evl_ha_skip_dismissed") === todayKey;
            const showAskSkip = isPlugged && a.action === "wait" && stratNow === "daily" && !dismissed && cheapOpt?.day_name;
            const askSkipHtml = showAskSkip ? `
              <div style="padding:9px 11px;border-radius:10px;background:rgba(15,23,42,.65);border:1px solid rgba(56,189,248,.45);display:grid;gap:6px">
                <div style="font-size:12px;color:#f8fafc"><strong>💬 Vil du springe i nat over og vente til ${esc(cheapOpt.day_name.toLowerCase())} kl. ${esc(cheapOpt.hour || "")}?</strong></div>
                <div class="muted xxs">Standardplanen gør bilen klar i morgen kl. <strong>${esc(rdyStr)}</strong> i de billigste timer. Venter du til ${esc(cheapOpt.day_name.toLowerCase())} (${cheapOpt.price != null ? cheapOpt.price.toFixed(2).replace(".", ",") : "?"} kr/kWh), sparer du ca. <strong>${Math.round(cheapOpt.savings_vs_today_dkk || a.savings_dkk || 0)} kr</strong>.</div>
                <div style="display:flex;gap:6px;flex-wrap:wrap">
                  <button type="button" class="pc-chip active" data-plan-strat="week_cheapest">✅ Ja, vent til ${esc(cheapOpt.day_name.toLowerCase())}</button>
                  <button type="button" class="pc-chip" id="btn-ha-skip-no">⚡ Nej, gør klar til kl. ${esc(rdyStr)}</button>
                </div>
              </div>
            ` : "";
            const sesTarget = a.session_target_soc != null ? Math.round(Number(a.session_target_soc)) : null;
            const acts = isPlugged ? [
              (sesTarget !== 100 && Math.round(Number(a.target_soc || 80)) < 100) ? `<button type="button" class="pc-chip active" data-ses-target="100">💯 Lad til 100 % denne gang (billigst til kl. ${esc(rdyStr)})</button>` : "",
              bridgeOpt ? `<button type="button" class="pc-chip active" data-plan-target="${bridgeOpt.bridge_target_soc}">🔋 Lad kun til ${bridgeOpt.bridge_target_soc} % (midlertidigt)</button>` : "",
              (stretchAdv && stretchAdv.recommended && Math.round(Number(a.target_soc || 80)) !== stretchAdv.suggested_soc) ? `<button type="button" class="pc-chip active" data-plan-target="${stretchAdv.suggested_soc}">🔋 Sæt mål til ${stretchAdv.suggested_soc} %</button>` : "",
              stratNow !== "daily" ? `<button type="button" class="pc-chip active" data-plan-strat="daily">⚡ Skift tilbage til i morgen kl. ${esc(rdyStr)}</button>` : "",
            ].filter(Boolean).join("") : "";
            const profs = Array.isArray(a.profiles) ? a.profiles : [];
            const rotMode = a.rotation_mode || "auto_week";
            const isoWk = a.current_iso_week || "";
            const profBarHtml = isPlugged && profs.length > 1 ? `
              <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center">
                <button type="button" class="pc-chip ${rotMode === "auto_week" ? "active" : ""}" data-ha-prof="auto_week|">🔄 Auto (uge ${isoWk} · ${isoWk % 2 === 0 ? "lige" : "ulige"})</button>
                ${profs.map((p) => {
                  const isAct = p.id === a.active_profile_id;
                  const wkTag = p.weeks === "odd" ? " · ulige" : (p.weeks === "even" ? " · lige" : "");
                  return `<button type="button" class="pc-chip ${rotMode === "manual" && isAct ? "active" : ""}" style="${isAct && rotMode === "auto_week" ? "border-color:rgba(74,222,128,.65);color:#bbf7d0" : ""}" data-ha-prof="manual|${esc(p.id)}">📍 ${esc(p.name)} (${Math.round(Number(p.round_trip_km || 0))} km${wkTag})</button>`;
                }).join("")}
              </div>
            ` : "";
            const skipExp = a.skip_expensive_advice || null;
            const skipExpHtml = !isPlugged ? "" : (sesTarget != null ? `
              <div style="padding:8px 10px;border-radius:9px;background:rgba(34,197,94,.14);border:1px solid rgba(74,222,128,.38);display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;font-size:11.5px;color:#bbf7d0">
                <span>🎯 <strong>Kun denne opladning:</strong> ${sesTarget} % (vender tilbage til ${Math.round(Number(a.target_soc || 100))} % næste gang).</span>
                <button type="button" class="pc-chip" id="btn-ha-ses-clear">✕ Fortryd</button>
              </div>
            ` : (skipExp ? `
              <div style="padding:8px 10px;border-radius:9px;background:rgba(245,158,11,.13);border:1px solid rgba(251,191,36,.42);display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;font-size:11.5px;color:#fde68a">
                <span>${esc(skipExp.text)}</span>
                <button type="button" class="pc-chip active" id="btn-ha-ses-set" data-ses="${skipExp.skip_target_soc}">✂️ Nøjes med ${skipExp.skip_target_soc} % (spar ${String(skipExp.saved_kr).replace(".", ",")} kr)</button>
              </div>
            ` : ""));
            return `
              <div style="margin-top:10px;padding:11px 13px;border-radius:13px;background:linear-gradient(135deg,rgba(14,165,233,.14),rgba(34,197,94,.10));border:1px solid rgba(56,189,248,.34);display:grid;gap:6px">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                  <strong style="font-size:12.5px;color:#f8fafc">🧭 Din Lade-assistent${profs.length > 1 && a.active_profile_name ? ` · <span style="color:#7dd3fc">${esc(a.active_profile_name)}</span>` : ""}</strong>
                  <span class="muted xxs">${!isPlugged ? "Ikke tilsluttet" : (stratNow === "daily" ? `Standard: klar kl. ${esc(rdyStr)}` : `Aktiv: ${stratNow === "week_cheapest" ? "⭐ Uge-Billigst" : "🛡️ Uge-Tryg"}`)} · Kan vente ${a.can_wait_days} dage</span>
                </div>
                ${profBarHtml}
                <div style="font-size:12.5px;color:#e2e8f0;line-height:1.42">${esc(a.headline)}</div>
                ${skipExpHtml}
                ${askSkipHtml}
                ${isPlugged && bridgeOpt ? `<div style="font-size:11.5px;color:#fde68a;line-height:1.38">${esc(bridgeOpt.text)}</div>` : ""}
                ${isPlugged && stretchAdv ? `<div style="font-size:11.5px;color:${stretchAdv.recommended ? "#bbf7d0" : "#cbd5e1"};line-height:1.38">${esc(stretchAdv.text)}</div>` : ""}
                ${acts ? `<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:2px">${acts}</div>` : ""}
              </div>
              ${isPlugged && a.planned_charge_applied ? `
                <div style="padding:8px 10px;border-radius:9px;background:rgba(56,189,248,.12);border:1px solid rgba(56,189,248,.35);font-size:11.5px;color:#e0f2fe;display:grid;gap:3px">
                  <div>⚡ <strong>Estimat efter planlagt ladning</strong> (${a.planned_from_soc} % → <strong>${a.planned_to_soc} %</strong> · +${String(a.planned_kwh || 0).replace(".", ",")} kWh · ca. ${Math.round(a.planned_cost || 0)} kr)</div>
                  <div class="muted xxs">Gammelt estimat før ladning (${a.planned_from_soc} %): tryg ${a.baseline_comfort_wait_days ?? "–"} dage${a.baseline_tomorrow_soc != null ? ` · i morgen ${a.baseline_tomorrow_soc} %` : ""}</div>
                </div>
              ` : ""}
              <div class="days-grid">${daysHtml}</div>
            `;
          })() : ""}
          ${showTopBar ? `
            <div class="pc-wrap">
              <div class="pc-head">
                <div>
                  <span class="pc-title">${isPlugged ? "⚡ Elpris &amp; ladeplan" : "⚡ Elpris &amp; prognose"}</span>
                  <span class="muted xxs" id="pc-src">${this._chartData?.source ? ` · ${esc(this._chartData.source)}` : ""}</span>
                </div>
                <div class="pc-ctrls">
                  <button type="button" class="pc-chip ${this._chartRes === 15 ? "active" : ""}" data-res="15">15 min</button>
                  <button type="button" class="pc-chip ${this._chartRes === 60 ? "active" : ""}" data-res="60">1 time</button>
                  <span style="width:4px"></span>
                  <button type="button" class="pc-chip ${this._chartHours === 12 ? "active" : ""}" data-hrs="12">12t</button>
                  <button type="button" class="pc-chip ${this._chartHours === 24 ? "active" : ""}" data-hrs="24">24t</button>
                  <button type="button" class="pc-chip ${this._chartHours === 36 ? "active" : ""}" data-hrs="36">36t</button>
                  <button type="button" class="pc-chip ${this._chartHours === 168 ? "active" : ""}" data-hrs="168">7d</button>
                </div>
              </div>
              <div class="pc-kpis" id="pc-kpis">Indlæser elpriser...</div>
              <div class="pc-canvas-box">
                <canvas id="pc-canvas"></canvas>
                <div id="pc-tip" class="pc-tip" hidden></div>
              </div>
              <div style="display:flex;flex-wrap:wrap;gap:10px;margin-top:8px;font-size:10.5px;color:#94a3b8">
                ${this._isV2() ? `<span style="display:inline-flex;align-items:center;gap:4px"><i style="width:9px;height:9px;border-radius:3px;background:#22c55e;display:inline-block"></i>Lader</span><span style="display:inline-flex;align-items:center;gap:4px"><i style="width:9px;height:9px;border-radius:3px;background:#8b5cf6;display:inline-block"></i>Venter på billig strøm</span><span style="display:inline-flex;align-items:center;gap:4px"><i style="width:9px;height:9px;border-radius:3px;background:#38bdf8;display:inline-block"></i>Batteri %</span>` : `<span style="display:inline-flex;align-items:center;gap:4px"><i style="width:9px;height:9px;border-radius:3px;background:#22c55e;display:inline-block"></i>⚡ Fuld ladning</span>
                <span style="display:inline-flex;align-items:center;gap:4px"><i style="width:9px;height:9px;border-radius:3px;background:#f59e0b;display:inline-block"></i>🔽 Reduceret styrke</span>
                <span style="display:inline-flex;align-items:center;gap:4px"><i style="width:9px;height:9px;border-radius:3px;background:#8b5cf6;display:inline-block"></i>⏸️ Venter (pause)</span>
                <span style="display:inline-flex;align-items:center;gap:4px"><i style="width:9px;height:9px;border-radius:3px;background:#7dd3fc;display:inline-block"></i>🛡️ Tryg</span>
                <span style="display:inline-flex;align-items:center;gap:4px"><i style="width:9px;height:9px;border-radius:3px;background:#86efac;display:inline-block"></i>⭐ Billigst</span>
                <span style="display:inline-flex;align-items:center;gap:4px"><i style="width:9px;height:9px;border-radius:3px;background:#38bdf8;display:inline-block"></i>SoC %</span>`}
              </div>
            </div>
          ` : ""}
          ${showDetails ? (() => {
            const strat = a.plan_strategy || "daily";
            const curSoc = Math.max(0, Math.min(100, Math.round(Number(a.soc ?? 0))));
            const tgtSoc = Math.round(Number(a.target_soc ?? 80));
            const rdyBy = String(a.ready_by || "07:00").slice(0, 5);
            const minSoc = Math.round(Number(a.min_soc ?? 20));
            const bonSoc = Math.max(tgtSoc, Math.min(100, Math.round(Number(a.bonus_soc ?? tgtSoc))));
            const prio = Number(a.priority || 1);
            const dryRun = Boolean(a.dry_run);
            const monthKwh = Number(a.month_kwh || 0);
            const refundRate = Number(a.refund_rate_kr || 0.89);
            const estRefund = monthKwh * refundRate;
            const cheapLim = a.cheap_price_limit != null && a.cheap_price_limit !== "" ? Number(a.cheap_price_limit) : null;
            const otAct = Boolean(a.one_time_active);
            const wpOn = Boolean(a.week_plan_enabled);
            const wp = (a.week_plan && typeof a.week_plan === "object") ? a.week_plan : {};
            const dayNames = ["Man", "Tir", "Ons", "Tor", "Fre", "Lør", "Søn"];
            const defaultOt = (() => {
              const d = new Date(Date.now() + 86400000);
              d.setHours(8, 0, 0, 0);
              return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
            })();
            return `
            <div class="gsec">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                <div>
                  <div class="gsec-title">🎚️ Visuelle batteri-zoner &amp; status</div>
                  <div class="gsec-desc">Hvid streg = nuværende batteri (${curSoc} %)${a.taper_extra_min ? ` · 📊 BMS-tapering +${a.taper_extra_min} min` : ""}${monthKwh > 0 ? ` · 🔋 Est. elrefusion denne md.: ${estRefund.toFixed(0)} kr` : ""}</div>
                </div>
                <button type="button" class="pc-chip ${dryRun ? "active" : ""}" style="${dryRun ? "border-color:rgba(251,191,36,.7);color:#fde68a;background:rgba(245,158,11,.22)" : ""}" id="btn-ha-dryrun">${dryRun ? "🧪 Dry-Run: AKTIV" : "🧪 Prøvekørsel (Dry-Run)"}</button>
              </div>
              <div style="position:relative;height:24px;border-radius:10px;overflow:hidden;background:rgba(148,163,184,.16);display:flex;border:1px solid rgba(148,163,184,.25)">
                <div style="width:${minSoc}%;background:linear-gradient(90deg,#ef4444,#f59e0b);display:flex;align-items:center;justify-content:center;font-size:10px;font-weight:800;color:#fff;overflow:hidden">🚨 ${minSoc}%</div>
                <div style="width:${Math.max(0, tgtSoc - minSoc)}%;background:linear-gradient(90deg,#16a34a,#22c55e);display:flex;align-items:center;justify-content:center;font-size:10px;font-weight:800;color:#fff;overflow:hidden">⚡ ${tgtSoc}%</div>
                ${bonSoc > tgtSoc ? `<div style="width:${bonSoc - tgtSoc}%;background:linear-gradient(90deg,#0284c7,#38bdf8);display:flex;align-items:center;justify-content:center;font-size:10px;font-weight:800;color:#fff;overflow:hidden">💸 ${bonSoc}%</div>` : ""}
                <div style="position:absolute;top:0;bottom:0;left:${curSoc}%;width:3px;background:#fff;box-shadow:0 0 8px #fff;transform:translateX(-50%)"></div>
              </div>
              <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;font-size:11px;color:#94a3b8">
                <span>Bonus-loft ved gratis strøm/sol:</span>
                <div style="display:flex;gap:4px;align-items:center;flex-wrap:wrap">
                  ${[80, 90, 100].map((b) => `<button type="button" class="pc-chip ${bonSoc === b ? "active" : ""}" data-plan-bonus="${b}">${b} %</button>`).join("")}
                  <span style="margin-left:6px">Prioritet:</span>
                  ${[1, 2, 3].map((pr) => `<button type="button" class="pc-chip ${prio === pr ? "active" : ""}" data-plan-prio="${pr}">P${pr}</button>`).join("")}
                </div>
              </div>
            </div>

            <div class="gsec">
              <div>
                <div class="gsec-title">🎯 1. Dagligt mål &amp; afgangstid</div>
                <div class="gsec-desc">Vælg hvor fuldt batteriet skal lades op, og hvornår bilen normalt skal være klar til at køre.</div>
              </div>
              <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px">
                <div class="rule-box">
                  <div class="rule-head"><span>🔋 Mål-batteri</span><span style="color:#facc15">${tgtSoc} %</span></div>
                  <div class="rule-help">Hvor mange procent bilen skal lades op til ved normal opladning.</div>
                  <div style="display:flex;gap:5px;flex-wrap:wrap">
                    ${[60, 80, 90, 100].map((p) => `<button type="button" class="pc-chip ${tgtSoc === p ? "active" : ""}" data-plan-target="${p}">${p} %</button>`).join("")}
                  </div>
                </div>
                <div class="rule-box">
                  <div class="rule-head"><span>🕒 Klar senest</span><span style="color:#38bdf8">${esc(rdyBy)}</span></div>
                  <div class="rule-help">Tidspunktet bilen skal være færdigladet til — EV Ledger finder de billigste timer inden da.</div>
                  <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center">
                    ${["06:30", "07:00", "08:00", "09:00"].map((t) => `<button type="button" class="pc-chip ${rdyBy === t ? "active" : ""}" data-plan-ready="${t}">${t}</button>`).join("")}
                    <input type="time" id="ha-ready-custom" value="${esc(rdyBy)}" style="padding:3px 6px;border-radius:7px;border:1px solid rgba(148,163,184,.25);background:rgba(15,23,42,.8);color:#e2e8f0;font-size:11px" />
                  </div>
                </div>
              </div>
            </div>

            <div class="gsec">
              <div>
                <div class="gsec-title">🧠 2. Lade-strategi (hvornår skal den lade?)</div>
                <div class="gsec-desc">Vælg om bilen skal lades op hver nat, eller automatisk vente til ugens billigste strøm ud fra din pendlerrute og vejrudsigten.</div>
              </div>
              <div class="strat-grid">
                <button type="button" class="strat-card ${strat === "daily" ? "active" : ""}" data-plan-strat="daily">
                  <div class="strat-top"><span>🕒 Daglig klar-tid</span>${strat === "daily" ? `<span class="strat-badge">Valgt</span>` : ""}</div>
                  <div class="strat-desc">Lader hver nat i de billigste timer, så bilen altid er klar til næste afgangstid.</div>
                </button>
                <button type="button" class="strat-card ${strat === "week_safe" ? "active" : ""}" data-plan-strat="week_safe">
                  <div class="strat-top"><span>🛡️ Uge-Tryg</span>${strat === "week_safe" ? `<span class="strat-badge">Valgt</span>` : ""}</div>
                  <div class="strat-desc">Venter automatisk til ugens billigste nat, så længe batteriet holder sig over 35 % i reserve.</div>
                </button>
                <button type="button" class="strat-card ${strat === "week_cheapest" ? "active" : ""}" data-plan-strat="week_cheapest">
                  <div class="strat-top"><span>⭐ Uge-Billigst</span>${strat === "week_cheapest" ? `<span class="strat-badge">Valgt</span>` : ""}</div>
                  <div class="strat-desc">Maksimer besparelsen — venter til ugens absolut billigste nat (ned til dit nød-minimum).</div>
                </button>
              </div>
              ${a.deferred_reason ? `<div class="muted xxs" style="color:#7dd3fc">${esc(a.deferred_reason)}</div>` : ""}
            </div>

            <div class="gsec">
              <div>
                <div class="gsec-title">🛡️ 3. Sikkerhed &amp; særregler (valgfri)</div>
                <div class="gsec-desc">Ekstra regler der kun griber ind ved lavt batteri, ekstremt billig strøm eller en enkeltstående langtur.</div>
              </div>
              <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:8px">
                <div class="rule-box">
                  <div class="rule-head"><span>🚨 Nød-minimum</span><span style="color:#fbbf24">${minSoc} %</span></div>
                  <div class="rule-help">Sikkerhedsnet: Er batteriet under denne grænse, lader bilen straks op hertil uanset elprisen.</div>
                  <div style="display:flex;gap:5px;flex-wrap:wrap">
                    ${[10, 15, 20, 25, 30].map((m) => `<button type="button" class="pc-chip ${minSoc === m ? "active" : ""}" data-plan-min="${m}">${m} %</button>`).join("")}
                  </div>
                </div>
                <div class="rule-box">
                  <div class="rule-head"><span>💸 Prisloft (billig strøm)</span><span style="color:#4ade80">${cheapLim != null ? cheapLim.toFixed(2).replace(".", ",") + " kr" : "Fra"}</span></div>
                  <div class="rule-help">Bonus-opladning: Falder elprisen under dette beløb (fx gratis/negativ strøm), fylder den straks op til dit mål.</div>
                  <div style="display:flex;gap:5px;flex-wrap:wrap">
                    <button type="button" class="pc-chip ${cheapLim == null ? "active" : ""}" data-plan-lim="off">Fra</button>
                    ${[0.0, 0.5, 0.8, 1.2].map((p) => `<button type="button" class="pc-chip ${cheapLim != null && Math.abs(cheapLim - p) < 0.01 ? "active" : ""}" data-plan-lim="${p}">${p.toFixed(2).replace(".", ",")} kr</button>`).join("")}
                  </div>
                </div>
                <div class="rule-box">
                  <div class="rule-head"><span>🚀 Engangs-langtur</span><span style="color:#a78bfa">${otAct ? `${Math.round(Number(a.one_time_target_soc || 100))} %` : "Ingen"}</span></div>
                  <div class="rule-help">Skal du på tur en enkelt dag? Overtrumfer midlertidigt ugeplanen og nulstilles automatisk bagefter.</div>
                  ${otAct ? `
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap">
                      <span style="font-size:11.5px;color:#e9d5ff"><strong>${esc(a.active_schedule_label || a.one_time_deadline)}</strong></span>
                      <button type="button" class="pc-chip" style="border-color:rgba(248,113,113,.5);color:#fca5a5" id="btn-plan-ot-clear">✕ Annullér</button>
                    </div>
                  ` : `
                    <div style="display:flex;gap:5px;flex-wrap:wrap;align-items:center">
                      <input type="datetime-local" id="ha-ot-dt" value="${defaultOt}" style="padding:4px 6px;border-radius:7px;border:1px solid rgba(148,163,184,.28);background:rgba(15,23,42,.8);color:#e2e8f0;font-size:11px;flex:1;min-width:140px" />
                      <select id="ha-ot-soc" style="padding:4px 6px;border-radius:7px;border:1px solid rgba(148,163,184,.28);background:rgba(15,23,42,.8);color:#e2e8f0;font-size:11px">
                        <option value="80">80 %</option><option value="90">90 %</option><option value="100" selected>100 %</option>
                      </select>
                      <button type="button" class="pc-chip active" id="btn-plan-ot-set">Sæt tur</button>
                    </div>
                  `}
                </div>
              </div>
            </div>

            <div class="gsec">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap">
                <div style="display:flex;align-items:center;gap:6px;font-size:13px;font-weight:800;color:#f8fafc">
                  <span>📅 4. Interaktivt kalenderskema</span>
                  <span style="font-size:10px;padding:2px 7px;border-radius:999px;background:${wpOn ? "rgba(34,197,94,.22)" : "rgba(148,163,184,.18)"};color:${wpOn ? "#86efac" : "#94a3b8"}">${wpOn ? "Aktiv (Skema-tilstand)" : "Slået fra i Smart/Auto"}</span>
                </div>
                ${wpOn ? `
                  <div style="display:flex;gap:5px;flex-wrap:wrap">
                    <button type="button" class="pc-chip" data-ha-wpreset="weekdays">🏢 Hverdage ${esc(rdyBy)}</button>
                    <button type="button" class="pc-chip" data-ha-wpreset="early">🌅 Tidlig 06:30</button>
                    <button type="button" class="pc-chip" data-ha-wpreset="sunday100">🔋 Søndag 100%</button>
                  </div>
                ` : ""}
              </div>
              <div class="gsec-desc" style="margin-top:-4px">${wpOn ? "Tryk direkte på ugedagen for at tænde/slukke, eller vælg tid og batteriprocent pr. dag — gemmes automatisk." : "Kalenderskemaet er adskilt fra ⚡ Smart (billigst) og er slået fra lige nu. Brug knappen 📅 Skema øverst for at aktivere det."}</div>
              ${wpOn ? `
                <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:7px">
                  ${dayNames.map((dn, idx) => {
                    const dc = wp[String(idx)] || { enabled: idx < 5, ready_by: idx < 5 ? rdyBy : "09:00", target_soc: tgtSoc };
                    const on = Boolean(dc.enabled);
                    const tm = String(dc.ready_by || "07:00").slice(0, 5);
                    const sc = Math.round(Number(dc.target_soc || 80));
                    return `<div class="ha-wp-day" data-wd="${idx}" style="border-radius:12px;overflow:hidden;background:rgba(30,41,59,.72);border:1px solid ${on ? "rgba(56,189,248,.5)" : "rgba(148,163,184,.16)"};opacity:${on ? "1" : ".52"}">
                      <button type="button" data-ha-wday="${idx}" style="width:100%;border:0;padding:7px 9px;display:flex;justify-content:space-between;align-items:center;background:${on ? "rgba(56,189,248,.16)" : "rgba(148,163,184,.08)"};color:#f8fafc;font-size:12px;font-weight:700;cursor:pointer">
                        <span>${dn}</span><span style="font-size:10px;color:${on ? "#86efac" : "#94a3b8"}">${on ? `${tm} · ${sc}%` : "Fri"}</span>
                      </button>
                      <div style="padding:6px 7px;display:grid;gap:5px">
                        <div style="height:5px;border-radius:999px;background:rgba(148,163,184,.18);overflow:hidden"><div style="height:100%;width:${on ? sc : 0}%;background:linear-gradient(90deg,#38bdf8,#4ade80)"></div></div>
                        <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:3px">
                          ${["06:30", "07:00", "08:00"].map((tp) => `<button type="button" class="pc-chip ${on && tm === tp ? "active" : ""}" style="padding:3px 2px;font-size:10px" data-ha-wtime="${idx}|${tp}">${tp}</button>`).join("")}
                        </div>
                        <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:3px">
                          ${[80, 90, 100].map((sp) => `<button type="button" class="pc-chip ${on && sc === sp ? "active" : ""}" style="padding:3px 2px;font-size:10px" data-ha-wsoc="${idx}|${sp}">${sp}%</button>`).join("")}
                        </div>
                      </div>
                    </div>`;
                  }).join("")}
                </div>
              ` : ""}
            </div>`;
          })() : ""}
          ${showDetails ? editPanel : ""}
          ${showDetails && enabled ? `
            <div class="headline ${cls}">${esc(a.headline)}</div>
            ${tiersHtml}
            ${smartTipsHtml}
            <div class="map-grid">
              <div id="map" class="map-box">${hasCoords ? "" : `<div class="muted xs" style="padding:14px">Klik <strong>Redigér rute → Beregn rute</strong> for at vise ruten på kortet.</div>`}</div>
              <div class="compare-box">
                <div class="kpi-pair">
                  <div class="kpi">
                    <span>Forventet ${a.weather_active ? "(vejr-justeret)" : ""}</span>
                    <strong style="color:#38bdf8">${a.expected_wh_per_km} Wh/km</strong>
                    <div class="muted xxs">${String(a.kwh_per_day).replace(".", ",")} kWh/dag${a.preheat_enabled ? " · inkl. varme" : ""}</div>
                  </div>
                  <div class="kpi">
                    <span>Faktisk gns.</span>
                    <strong style="color:#4ade80">${a.actual_avg_wh_per_km ? `${a.actual_avg_wh_per_km} Wh/km` : "–"}</strong>
                    <div class="muted xxs">${a.actual_avg_wh_per_km ? `${((a.actual_avg_wh_per_km * a.round_trip_km) / 1000).toFixed(1).replace(".", ",")} kWh/dag` : "Fra køreture"}</div>
                  </div>
                </div>
                <div class="muted xxs"><strong>Faktisk kørsel de seneste dage:</strong></div>
                ${a.learning?.active ? `<div class="muted xxs" style="color:#7dd3fc">🧠 Selvlært fra <strong>${a.learning.trips_used} ture</strong> (${a.learning.route_matches} på ruten): ${a.learning.wh_at_18c} Wh/km @18°C → ${a.learning.wh_at_0c} Wh/km @0°C</div>` : ""}
                <div class="actual-list">${actualRows}</div>
              </div>
            </div>
          ` : ""}
        </ha-card>
      `;

      this.shadowRoot.getElementById("btn-toggle-edit")?.addEventListener("click", () => {
        this._editOpen = !this._editOpen;
        if (!this._editOpen) this._editProfiles = null;
        this._pendingRoute = null;
        this._render();
      });

      this.shadowRoot.querySelectorAll(".mode-btn").forEach((btn) => {
        btn.addEventListener("click", async (ev) => {
          ev.preventDefault();
          const mode = btn.dataset.mode;
          const activeKey = this._activeModeKey();
          // EV Ledger 2.x: Smart and Lad nu are sent also when already chosen (that press clears a stop or a failed start).
          const again = this._isV2() && mode !== "off";
          if (mode === activeKey && mode !== "onetime" && !again) {
            // Already chosen: a tap only takes back another button that waits for its second tap.
            if (this._armedMode) { clearTimeout(this._armTimer); this._armedMode = null; this._syncModeButtons(); }
            return;
          }
          if (this._armedMode === mode) {
            clearTimeout(this._armTimer);
            this._armedMode = null;
            this._syncModeButtons();
            const vid = a.vehicle_id;
            if (mode === "onetime") {
              this._topOtOpen = !this._topOtOpen;
              const dr = this.shadowRoot.getElementById("top-ot-drawer");
              if (dr) { dr.hidden = !this._topOtOpen; dr.style.display = this._topOtOpen ? "flex" : "none"; }
              return;
            }
            this._topOtOpen = false;
            const dr = this.shadowRoot.getElementById("top-ot-drawer");
            if (dr) { dr.hidden = true; dr.style.display = "none"; }
            if (this._isV2()) {
              // One choice, one call. The plan itself is edited in one place and is never changed by these buttons.
              const now = String(this._hass?.states?.[this._config.mode_entity]?.state || "").toLowerCase();
              const option = mode === "smart" && now === "price_cap" ? "price_cap" : mode; // Smart keeps the price limit
              if (this._sentMode?.option === option && Date.now() - this._sentMode.at < 3000) return; // a double tap
              this._sentMode = { option, at: Date.now() };
              await this._hass.callService("select", "select_option", { entity_id: this._config.mode_entity, option });
            } else if (mode === "schedule" && vid) {
              await this._hass.callService("evledger_server", "save_vehicle_plan", {
                vehicle_id: vid,
                plan: { charge_mode: "smart", week_plan_enabled: true, one_time_deadline: "", one_time_target_soc: null },
              });
            } else if (mode === "smart" && vid) {
              await this._hass.callService("evledger_server", "save_vehicle_plan", {
                vehicle_id: vid,
                plan: { charge_mode: "smart", week_plan_enabled: false, one_time_deadline: "", one_time_target_soc: null },
              });
            } else {
              await this._hass.callService("select", "select_option", {
                entity_id: this._config.mode_entity,
                option: mode,
              });
            }
            setTimeout(() => this._fetchPriceChart(true), 1200);
            return;
          }
          clearTimeout(this._armTimer);
          this._armedMode = mode;
          this._syncModeButtons();
          this._armTimer = setTimeout(() => {
            this._armedMode = null;
            this._syncModeButtons();
          }, 5000);
        });
      });

      this.shadowRoot.getElementById("top-ot-close")?.addEventListener("click", () => {
        this._topOtOpen = false;
        const dr = this.shadowRoot.getElementById("top-ot-drawer");
        if (dr) { dr.hidden = true; dr.style.display = "none"; }
      });
      this.shadowRoot.getElementById("top-ot-save")?.addEventListener("click", async () => {
        const dt = this.shadowRoot.getElementById("top-ot-dt")?.value;
        const soc = Number(this.shadowRoot.getElementById("top-ot-soc")?.value || 100);
        if (!dt || !a.vehicle_id) return;
        this._topOtOpen = false;
        const dr = this.shadowRoot.getElementById("top-ot-drawer");
        if (dr) { dr.hidden = true; dr.style.display = "none"; }
        await this._hass.callService("evledger_server", "save_vehicle_plan", {
          vehicle_id: a.vehicle_id,
          plan: { charge_mode: "smart", one_time_deadline: dt, one_time_target_soc: soc },
        });
        setTimeout(() => this._fetchPriceChart(true), 1200);
      });
      this.shadowRoot.getElementById("top-ot-cancel")?.addEventListener("click", async () => {
        if (!a.vehicle_id) return;
        this._topOtOpen = false;
        const dr = this.shadowRoot.getElementById("top-ot-drawer");
        if (dr) { dr.hidden = true; dr.style.display = "none"; }
        await this._hass.callService("evledger_server", "save_vehicle_plan", {
          vehicle_id: a.vehicle_id,
          plan: { one_time_deadline: "", one_time_target_soc: null },
        });
        setTimeout(() => this._fetchPriceChart(true), 1200);
      });

      if (showTopBar) this._initPriceChart();
      this._bindPlanHandlers(a);
      if (showDetails && this._editOpen) this._bindEditHandlers(a);
      if (showDetails && enabled && hasCoords) this._mountMap(a, mapKey);
      if (prevH > 0) requestAnimationFrame(() => { this.style.minHeight = ""; });
    }

    _bindPlanHandlers(a) {
      const vid = a.vehicle_id;
      if (!vid || !this._hass) return;
      const sendPlan = async (plan) => {
        await this._hass.callService("evledger_server", "save_vehicle_plan", { vehicle_id: vid, plan });
      };
      this.shadowRoot.getElementById("btn-ha-ses-set")?.addEventListener("click", (ev) => {
        const s = Number(ev.currentTarget.dataset.ses);
        if (s) sendPlan({ session_target_soc: s });
      });
      this.shadowRoot.getElementById("btn-ha-ses-clear")?.addEventListener("click", () => {
        sendPlan({ session_target_soc: null });
      });
      this.shadowRoot.querySelectorAll("[data-ses-target]").forEach((b) => {
        b.addEventListener("click", () => {
          const s = Number(b.dataset.sesTarget);
          if (s) sendPlan({ session_target_soc: s, plan_strategy: "daily" });
        });
      });
      this.shadowRoot.querySelectorAll("[data-ha-prof]").forEach((b) => {
        b.addEventListener("click", () => {
          const [rot, pid] = b.dataset.haProf.split("|");
          const curCm = {
            enabled: Boolean(a.enabled),
            home_address: a.home_address || "",
            dest_address: a.dest_address || "",
            round_trip_km: Number(a.round_trip_km || 0),
            days: a.commute_days || [0, 1, 2, 3, 4],
            wh_per_km: Number(a.base_wh_per_km || 175),
            comfort_soc: Number(a.comfort_soc || 35),
            preheat_enabled: a.preheat_enabled !== false,
            profiles: a.profiles || [],
            rotation_mode: rot,
            ...(pid ? { active_profile_id: pid } : {}),
          };
          this._hass.callService("evledger_server", "save_commute", { vehicle_id: vid, commute_config: curCm });
        });
      });
      this.shadowRoot.getElementById("btn-ha-skip-no")?.addEventListener("click", () => {
        localStorage.setItem("evl_ha_skip_dismissed", new Date().toISOString().slice(0, 10));
        this._render();
      });
      this.shadowRoot.querySelectorAll("[data-plan-bonus]").forEach((b) => {
        b.addEventListener("click", () => sendPlan({ bonus_soc: Number(b.dataset.planBonus) }));
      });
      this.shadowRoot.querySelectorAll("[data-plan-prio]").forEach((b) => {
        b.addEventListener("click", () => sendPlan({ priority: Number(b.dataset.planPrio) }));
      });
      this.shadowRoot.getElementById("btn-ha-dryrun")?.addEventListener("click", () => {
        this._hass.callService("evledger_server", "set_dry_run", { enabled: !Boolean(a.dry_run) });
      });
      this.shadowRoot.querySelectorAll("[data-plan-target]").forEach((b) => {
        b.addEventListener("click", () => sendPlan({ target_soc: Number(b.dataset.planTarget) }));
      });
      this.shadowRoot.querySelectorAll("[data-plan-ready]").forEach((b) => {
        b.addEventListener("click", () => sendPlan({ ready_by: b.dataset.planReady }));
      });
      this.shadowRoot.getElementById("ha-ready-custom")?.addEventListener("change", (ev) => {
        if (ev.target.value) sendPlan({ ready_by: ev.target.value.slice(0, 5) });
      });
      this.shadowRoot.querySelectorAll("[data-plan-strat]").forEach((b) => {
        b.addEventListener("click", () => sendPlan({ plan_strategy: b.dataset.planStrat }));
      });
      this.shadowRoot.querySelectorAll("[data-plan-min]").forEach((b) => {
        b.addEventListener("click", () => sendPlan({ min_soc: Number(b.dataset.planMin) }));
      });
      this.shadowRoot.querySelectorAll("[data-plan-lim]").forEach((b) => {
        b.addEventListener("click", () => {
          const v = b.dataset.planLim;
          sendPlan({ cheap_price_limit: v === "off" ? null : Number(v) });
        });
      });
      this.shadowRoot.getElementById("btn-plan-ot-set")?.addEventListener("click", () => {
        const dt = this.shadowRoot.getElementById("ha-ot-dt")?.value;
        const soc = Number(this.shadowRoot.getElementById("ha-ot-soc")?.value || 100);
        if (dt) sendPlan({ one_time_deadline: dt, one_time_target_soc: soc });
      });
      this.shadowRoot.getElementById("btn-plan-ot-clear")?.addEventListener("click", () => {
        sendPlan({ one_time_deadline: "", one_time_target_soc: null });
      });
      const getWp = () => {
        const cur = (a.week_plan && typeof a.week_plan === "object") ? a.week_plan : {};
        const defT = String(a.ready_by || "06:15").slice(0, 5);
        const defS = Math.round(Number(a.target_soc ?? 100));
        const out = {};
        for (let i = 0; i < 7; i++) {
          const k = String(i);
          const d = cur[k] || { enabled: i < 5, ready_by: i < 5 ? defT : "09:00", target_soc: defS };
          out[k] = { enabled: Boolean(d.enabled), ready_by: String(d.ready_by || defT).slice(0, 5), target_soc: Math.round(Number(d.target_soc ?? defS)) };
        }
        return out;
      };
      this.shadowRoot.getElementById("ha-wp-enabled")?.addEventListener("change", (ev) => {
        sendPlan({ week_plan_enabled: Boolean(ev.target.checked), week_plan: getWp() });
      });
      this.shadowRoot.querySelectorAll("[data-ha-wpreset]").forEach((b) => {
        b.addEventListener("click", () => {
          const wp = getWp();
          const p = b.dataset.haWpreset;
          const defT = String(a.ready_by || "06:15").slice(0, 5);
          const defS = Math.round(Number(a.target_soc ?? 100));
          for (let i = 0; i < 7; i++) {
            const k = String(i);
            if (p === "weekdays") wp[k] = { enabled: i < 5, ready_by: defT, target_soc: defS };
            else if (p === "early") wp[k] = { enabled: i < 5, ready_by: "06:30", target_soc: defS };
            else if (p === "sunday100" && i === 6) wp[k] = { enabled: true, ready_by: "09:00", target_soc: 100 };
          }
          sendPlan({ week_plan_enabled: true, week_plan: wp });
        });
      });
      this.shadowRoot.querySelectorAll("[data-ha-wday]").forEach((b) => {
        b.addEventListener("click", () => {
          const wp = getWp();
          const k = b.dataset.haWday;
          wp[k].enabled = !wp[k].enabled;
          sendPlan({ week_plan_enabled: true, week_plan: wp });
        });
      });
      this.shadowRoot.querySelectorAll("[data-ha-wtime]").forEach((b) => {
        b.addEventListener("click", () => {
          const [k, tm] = b.dataset.haWtime.split("|");
          const wp = getWp();
          wp[k].enabled = true;
          wp[k].ready_by = tm;
          sendPlan({ week_plan_enabled: true, week_plan: wp });
        });
      });
      this.shadowRoot.querySelectorAll("[data-ha-wsoc]").forEach((b) => {
        b.addEventListener("click", () => {
          const [k, sc] = b.dataset.haWsoc.split("|");
          const wp = getWp();
          wp[k].enabled = true;
          wp[k].target_soc = Number(sc);
          sendPlan({ week_plan_enabled: true, week_plan: wp });
        });
      });
    }

    async _fetchPriceChart(force = false) {
      if (!this._hass) return;
      const now = Date.now();
      if (!force && this._chartData && (now - this._chartFetchedAt) < 30000) return;
      this._chartFetchedAt = now;
      try {
        const vid = this._getState()?.attributes?.vehicle_id || "my_ev";
        const data = await this._callServiceWithResponse("get_price_chart", { vehicle_id: vid });
        if (data && Array.isArray(data.slots)) {
          this._chartData = data;
          const srcEl = this.shadowRoot.getElementById("pc-src");
          if (srcEl && data.source) srcEl.textContent = ` · ${data.source}`;
          this._drawPriceChart();
        }
      } catch {
        // Ignore transient fetch errors
      }
    }

    _initPriceChart() {
      const root = this.shadowRoot;
      root.querySelectorAll("[data-res]").forEach((b) => {
        b.addEventListener("click", () => {
          this._chartRes = Number(b.dataset.res);
          root.querySelectorAll("[data-res]").forEach((x) => x.classList.toggle("active", Number(x.dataset.res) === this._chartRes));
          this._drawPriceChart();
        });
      });
      root.querySelectorAll("[data-hrs]").forEach((b) => {
        b.addEventListener("click", () => {
          this._chartHours = Number(b.dataset.hrs);
          root.querySelectorAll("[data-hrs]").forEach((x) => x.classList.toggle("active", Number(x.dataset.hrs) === this._chartHours));
          this._drawPriceChart();
        });
      });
      const canvas = root.getElementById("pc-canvas");
      const tip = root.getElementById("pc-tip");
      if (canvas && !canvas._evlBound) {
        canvas._evlBound = true;
        canvas.addEventListener("mousemove", (e) => {
          const rect = canvas.getBoundingClientRect();
          const mx = e.clientX - rect.left;
          const hit = this._chartBars.findIndex((b) => mx >= b.x && mx <= b.x + b.w);
          if (hit !== this._chartHover) {
            this._chartHover = hit;
            this._drawPriceChart();
          }
          if (hit >= 0 && tip) {
            const b = this._chartBars[hit];
            const tStr = new Date(b.startMs).toLocaleTimeString("da-DK", { hour: "2-digit", minute: "2-digit" });
            const dStr = new Date(b.startMs).toLocaleDateString("da-DK", { weekday: "short" });
            tip.innerHTML = `<strong>${dStr} kl. ${tStr}</strong><br>${b.price.toFixed(2).replace(".", ",")} kr/kWh${b.isSafe ? `<br><span style="color:#7dd3fc">🛡️ Trygt ladevindue</span>` : ""}${b.isCheapest ? `<br><span style="color:#86efac">⭐ Absolut billigst vindue</span>` : ""}${b.planned ? (b.throttled ? `<br><span style="color:#fcd34d">🔽 Reduceret ladning (~${b.amps} A · ${String(b.kw).replace(".", ",")} kW)</span>` : `<br><span style="color:#4ade80">⚡ Fuld ladning (${b.amps || 16} A · ${String(b.kw || 11).replace(".", ",")} kW)</span>`) : (b.waiting ? `<br><span style="color:#ddd6fe">⏸️ Venter på billigere strøm</span>` : "")}${b.soc != null ? `<br><span style="color:#7dd3fc">Forventet SoC: ${Math.round(b.soc)} %</span>` : ""}`;
            tip.hidden = false;
            const left = Math.min(rect.width - 155, Math.max(6, mx + 10));
            tip.style.left = `${left}px`;
            tip.style.top = "8px";
          } else if (tip) {
            tip.hidden = true;
          }
        });
        canvas.addEventListener("mouseleave", () => {
          this._chartHover = -1;
          if (tip) tip.hidden = true;
          this._drawPriceChart();
        });
      }
      if (this._chartData) {
        this._drawPriceChart();
      }
      this._fetchPriceChart(false);
    }

    _drawPriceChart() {
      const root = this.shadowRoot;
      const canvas = root.getElementById("pc-canvas");
      const kpis = root.getElementById("pc-kpis");
      const d = this._chartData;
      if (!canvas || !d || !Array.isArray(d.slots) || !d.slots.length) return;

      const nowMs = Date.now();
      const endMs = nowMs + this._chartHours * 3600 * 1000;
      const raw = d.slots
        .map((s) => ({ startMs: Date.parse(s.start), endMs: Date.parse(s.end), price: Number(s.price) || 0, estimated: !!s.estimated }))
        .filter((s) => Number.isFinite(s.startMs) && s.endMs > nowMs - 900000 && s.startMs < endMs)
        .sort((a, b) => a.startMs - b.startMs);
      if (!raw.length) return;

      let bars = raw;
      const effRes = this._chartHours >= 168 ? 60 : this._chartRes;
      if (effRes === 60) {
        const byHr = new Map();
        for (const s of raw) {
          const hk = Math.floor(s.startMs / 3600000) * 3600000;
          if (!byHr.has(hk)) byHr.set(hk, { startMs: hk, endMs: hk + 3600000, sum: 0, n: 0, estimated: false });
          const g = byHr.get(hk);
          g.sum += s.price;
          g.n += 1;
          g.estimated = g.estimated || s.estimated;
        }
        bars = Array.from(byHr.values()).map((g) => ({ startMs: g.startMs, endMs: g.endMs, price: g.sum / g.n, estimated: g.estimated }));
      }

      // Mark Safe (🛡️ Tryg) and Cheapest (⭐ Billigst) 3-hour commute windows in the chart
      const advA = this._getState()?.attributes || {};
      const parseWin = (opt) => {
        if (!opt?.date || !opt?.hour) return null;
        const sMs = Date.parse(`${opt.date}T${opt.hour}:00`);
        return Number.isFinite(sMs) ? { s: sMs, e: sMs + 3 * 3600000 } : null;
      };
      const safeWin = parseWin(advA.safe_option);
      const cheapWin = parseWin(advA.cheapest_option);

      const blocks = (d.blocks || []).map((bl) => ({
        s: Date.parse(bl.start),
        e: Date.parse(bl.end),
        throttled: Boolean(bl.throttled),
        amps: bl.amps || 16,
        kw: bl.kw || 11.0,
      })).filter((b) => Number.isFinite(b.s) && Number.isFinite(b.e));
      const planEndMs = blocks.length ? Math.max(...blocks.map((bl) => bl.e)) : 0;
      const socStart = d.soc != null ? Number(d.soc) : null;
      const socTarget = Number(d.target_soc || 80);
      let plannedCount = 0;
      let throttledCount = 0;
      bars.forEach((b) => {
        const mb = blocks.find((bl) => b.startMs < bl.e && b.endMs > bl.s);
        b.planned = Boolean(mb);
        b.throttled = Boolean(mb && mb.throttled);
        b.amps = mb ? mb.amps : 0;
        b.kw = mb ? mb.kw : 0;
        b.waiting = !b.planned && planEndMs > nowMs && b.startMs < planEndMs;
        b.isSafe = !!(safeWin && b.startMs < safeWin.e && b.endMs > safeWin.s);
        b.isCheapest = !!(cheapWin && b.startMs < cheapWin.e && b.endMs > cheapWin.s);
        if (b.planned) plannedCount += 1;
        if (b.throttled) throttledCount += 1;
      });
      let pSeen = 0;
      bars.forEach((b) => {
        if (socStart != null) {
          if (b.planned && plannedCount > 0) pSeen += 1;
          b.soc = plannedCount > 0 ? Math.min(socTarget, socStart + ((socTarget - socStart) * (pSeen / plannedCount))) : socStart;
        } else {
          b.soc = null;
        }
      });

      const prices = bars.map((b) => b.price);
      const minP = Math.min(...prices);
      const maxP = Math.max(...prices, 0.5);
      const avgP = prices.reduce((a, b) => a + b, 0) / prices.length;
      const plugId = String(this._config.entity || "").replace(/^sensor\./, "binary_sensor.").replace(/_commute_advisor$/, "_plugged_in");
      const isPlugged = this._hass?.states?.[plugId]?.state === "on";
      const firstPlanBar = bars.find((b) => b.planned);
      const startHm = firstPlanBar ? `${String(new Date(firstPlanBar.startMs).getHours()).padStart(2, "0")}:${String(new Date(firstPlanBar.startMs).getMinutes()).padStart(2, "0")}` : null;
      const endHm = planEndMs ? `${String(new Date(planEndMs).getHours()).padStart(2, "0")}:${String(new Date(planEndMs).getMinutes()).padStart(2, "0")}` : null;
      const estCost = d.planned_cost != null ? `${Number(d.planned_cost).toFixed(2).replace(".", ",")} kr` : null;
      const estKwh = d.planned_kwh != null ? `${String(d.planned_kwh).replace(".", ",")} kWh` : null;
      const planMeta = [estKwh, estCost, d.ready_by ? `klar kl. ${esc(d.ready_by)}` : null].filter(Boolean).join(" · ");
      const nowBar = bars.find((b) => b.startMs <= nowMs && b.endMs > nowMs) || bars[0];
      if (kpis) {
        const said = this._isV2() ? this._statusText() : "";
        const plugBadge = said
          ? `<div style="width:100%;padding:6px 10px;border-radius:8px;background:${isPlugged ? "rgba(34,197,94,.13);border:1px solid rgba(74,222,128,.36);color:#bbf7d0" : "rgba(245,158,11,.12);border:1px solid rgba(251,191,36,.38);color:#fde68a"};font-size:11.5px">🔌 ${esc(said)}</div>`
          : isPlugged
          ? `<div style="width:100%;padding:6px 10px;border-radius:8px;background:rgba(34,197,94,.13);border:1px solid rgba(74,222,128,.36);color:#bbf7d0;font-size:11.5px">🔌 <strong>Tilsluttet</strong> — ${startHm ? `⚡ Starter ladning kl. <strong>${startHm}</strong>${endHm ? ` (færdig ca. ${endHm})` : ""}${planMeta ? ` · ${planMeta}` : ""}` : (socStart != null && socStart >= socTarget ? `batteriet (${Math.round(socStart)} %) har nået målet (${Math.round(socTarget)} %)` : "aktiv ladeplan")}</div>`
          : `<div style="width:100%;padding:6px 10px;border-radius:8px;background:rgba(245,158,11,.12);border:1px solid rgba(251,191,36,.38);color:#fde68a;font-size:11.5px">🔌 <strong>Ikke tilsluttet lige nu</strong> — ${startHm ? `forventet start kl. <strong>${startHm}</strong> hvis du sætter bilen i i dag${planMeta ? ` (${planMeta})` : ""}` : (socStart != null && socStart >= socTarget ? `batteriet (${Math.round(socStart)} %) er allerede over målet (${Math.round(socTarget)} %)` : `viser elpriser og forventet ladevindue`)}</div>`;
        kpis.innerHTML = `
          ${plugBadge}
          <span>Nu: <b>${nowBar.price.toFixed(2).replace(".", ",")} kr</b></span>
          <span>Billigst: <b style="color:#4ade80">${minP.toFixed(2).replace(".", ",")} kr</b></span>
          <span>Dyrest: <b style="color:#f87171">${maxP.toFixed(2).replace(".", ",")} kr</b></span>
          <span>Gns.: <b>${avgP.toFixed(2).replace(".", ",")} kr</b></span>
          ${advA.safe_option?.day_name ? `<span style="color:#7dd3fc">🛡️ Tryg: <b>${esc(advA.safe_option.day_name)} ${esc(advA.safe_option.hour || "")}</b></span>` : ""}
          ${advA.cheapest_option?.day_name ? `<span style="color:#86efac">⭐ Billigst: <b>${esc(advA.cheapest_option.day_name)} ${esc(advA.cheapest_option.hour || "")}</b></span>` : ""}
          ${plannedCount > 0 && !this._isV2() ? `<span style="color:#4ade80">🟢 Fuld (${plannedCount - throttledCount})</span>` : ""}
          ${throttledCount > 0 ? `<span style="color:#fcd34d">🟠 Reduceret (${throttledCount})</span>` : ""}
          ${planEndMs > nowMs && !this._isV2() ? `<span style="color:#c4b5fd">🟣 Venter</span>` : ""}
        `;
      }

      const rect = canvas.getBoundingClientRect();
      const w = Math.max(260, Math.floor(rect.width));
      const h = Math.max(150, Math.floor(rect.height));
      const dpr = window.devicePixelRatio || 1;
      canvas.width = w * dpr;
      canvas.height = h * dpr;
      const ctx = canvas.getContext("2d");
      ctx.scale(dpr, dpr);
      ctx.clearRect(0, 0, w, h);

      const padL = 33, padR = 33, padT = 14, padB = 24;
      const plotW = w - padL - padR;
      const plotH = h - padT - padB;
      const yMax = Math.ceil(maxP * 1.15 * 10) / 10;

      // Grid lines + Y labels (kr left, SoC % right)
      ctx.font = "10.5px system-ui, sans-serif";
      [0, 0.5, 1].forEach((f) => {
        const val = yMax * f;
        const y = padT + plotH * (1 - f);
        ctx.strokeStyle = f === 0 ? "rgba(255,255,255,0.16)" : "rgba(255,255,255,0.06)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(padL, y);
        ctx.lineTo(w - padR, y);
        ctx.stroke();

        ctx.fillStyle = "#94a3b8";
        ctx.textAlign = "right";
        ctx.fillText(`${val.toFixed(1).replace(".", ",")} kr`, padL - 4, y + 3);

        ctx.fillStyle = "#a5b4fc";
        ctx.textAlign = "left";
        ctx.fillText(`${Math.round(f * 100)}%`, w - padR + 4, y + 3);
      });

      // Dashed average price line
      const ay = padT + plotH - (avgP / yMax) * plotH;
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(148,163,184,0.35)";
      ctx.beginPath();
      ctx.moveTo(padL, ay);
      ctx.lineTo(w - padR, ay);
      ctx.stroke();
      ctx.restore();

      const step = plotW / bars.length;
      const gap = effRes === 15 ? Math.max(1, step * 0.16) : Math.max(1, Math.min(8, step * 0.22));
      const bw = Math.max(2, step - gap);
      const lowThr = avgP * 0.85;
      const highThr = avgP * 1.18;

      this._chartBars = [];
      let safeX = null, cheapX = null;
      let prevDay = "";
      bars.forEach((b, i) => {
        const x0 = padL + i * step;
        const bx = x0 + gap / 2;
        const bh = Math.max(4, (Math.max(0, b.price) / yMax) * plotH);
        const y = padT + plotH - bh;
        this._chartBars.push({ ...b, x: x0, w: step });

        const dKey = new Date(b.startMs).toISOString().slice(0, 10);
        if (prevDay && dKey !== prevDay) {
          ctx.strokeStyle = "rgba(148,163,184,0.22)";
          ctx.lineWidth = 1;
          ctx.beginPath();
          ctx.moveTo(x0, padT);
          ctx.lineTo(x0, padT + plotH);
          ctx.stroke();
        }
        prevDay = dKey;

        if (b.isSafe) {
          if (safeX == null) safeX = x0;
          ctx.fillStyle = "rgba(56, 189, 248, 0.24)";
          ctx.fillRect(x0, padT, step, plotH);
        }
        if (b.isCheapest) {
          if (cheapX == null) cheapX = x0;
          ctx.fillStyle = "rgba(74, 222, 128, 0.26)";
          ctx.fillRect(x0, padT, step, plotH);
        }
        if (b.planned) {
          ctx.fillStyle = b.throttled ? "rgba(245, 158, 11, 0.18)" : "rgba(34, 197, 94, 0.14)";
          ctx.fillRect(x0, padT, step, plotH);
        } else if (b.waiting) {
          ctx.fillStyle = "rgba(167, 139, 250, 0.08)";
          ctx.fillRect(x0, padT, step, plotH);
        }
        let col = b.planned ? (b.throttled ? "#f59e0b" : "#22c55e") : (b.waiting ? "#8b5cf6" : (b.price <= lowThr ? "#38bdf8" : (b.price >= highThr ? "#f97316" : "#64748b")));
        if (b.estimated) ctx.globalAlpha = 0.72;
        else if (b.waiting) ctx.globalAlpha = 0.42;
        else if (b.planned && !isPlugged) ctx.globalAlpha = 0.68;
        else if (b.planned) ctx.globalAlpha = 0.92;
        else ctx.globalAlpha = 0.62;
        if (i === this._chartHover) ctx.globalAlpha = 1;

        ctx.fillStyle = col;
        ctx.beginPath();
        if (ctx.roundRect) {
          ctx.roundRect(bx, y, bw, bh, [5, 5, 2, 2]);
        } else {
          ctx.rect(bx, y, bw, bh);
        }
        ctx.fill();
        ctx.globalAlpha = 1;

        if (i === this._chartHover) {
          ctx.strokeStyle = "#ffffff";
          ctx.lineWidth = 1.5;
          ctx.stroke();
        }

        if (b.planned && !isPlugged) {
          ctx.save();
          ctx.setLineDash([3, 2]);
          ctx.strokeStyle = b.throttled ? "#fcd34d" : "#86efac";
          ctx.lineWidth = 1.2;
          ctx.stroke();
          ctx.restore();
        }

        if (b.planned) {
          if (i === 0 || !bars[i - 1]?.planned || bars[i - 1]?.throttled !== b.throttled) {
            ctx.fillStyle = b.throttled ? "#fcd34d" : "#86efac";
            ctx.font = "11px system-ui, sans-serif";
            ctx.textAlign = "center";
            ctx.fillText(b.throttled ? "🔽" : "⚡", x0 + step / 2, Math.max(padT + 11, y - 5));
          }
        } else if (b.waiting) {
          ctx.fillStyle = "rgba(167, 139, 250, 0.75)";
          ctx.fillRect(bx, padT + plotH - 3, bw, 3);
        }
      });

      // Labels for Safe (🛡️ Tryg) and Cheapest (⭐ Billigst) windows
      ctx.font = "bold 10px system-ui, sans-serif";
      ctx.textAlign = "left";
      if (safeX != null) {
        const lx = Math.min(w - padR - 46, Math.max(padL + 2, safeX));
        ctx.fillStyle = "#7dd3fc";
        ctx.fillText("🛡️ Tryg", lx, padT + 10);
      }
      if (cheapX != null) {
        const lx = Math.min(w - padR - 58, Math.max(padL + 2, cheapX));
        const ly = (safeX != null && Math.abs(cheapX - safeX) < 55) ? padT + 22 : padT + 10;
        ctx.fillStyle = "#86efac";
        ctx.fillText("⭐ Billigst", lx, ly);
      }

      // Expected SoC line (#a5b4fc smooth curve like Web-UI)
      if (socStart != null) {
        ctx.beginPath();
        ctx.strokeStyle = "#a5b4fc";
        ctx.lineWidth = 2.4;
        ctx.lineJoin = "round";
        bars.forEach((b, i) => {
          const cx = padL + i * step + step / 2;
          const cy = padT + plotH - ((b.soc || 0) / 100) * plotH;
          if (i === 0) ctx.moveTo(cx, cy);
          else ctx.lineTo(cx, cy);
        });
        ctx.stroke();
      }

      // X axis time ticks
      ctx.textAlign = "center";
      ctx.font = "10.5px system-ui, sans-serif";
      const tickEvery = Math.max(1, Math.round(bars.length / 7));
      bars.forEach((b, i) => {
        if (i === 0 || i % tickEvery === 0 || i === bars.length - 1) {
          const dt = new Date(b.startMs);
          const lbl = i === 0
            ? "Nu"
            : (this._chartHours >= 168
                ? dt.toLocaleDateString("da-DK", { weekday: "short" })
                : dt.toLocaleTimeString("da-DK", { hour: "2-digit", minute: "2-digit" }));
          ctx.fillStyle = i === 0 ? "#38bdf8" : "#94a3b8";
          ctx.fillText(lbl, padL + i * step + step / 2, h - 7);
        }
      });

      // Hover crosshair + SoC dot
      if (this._chartHover >= 0 && this._chartBars[this._chartHover]) {
        const hb = this._chartBars[this._chartHover];
        const cx = hb.x + step / 2;
        ctx.save();
        ctx.strokeStyle = "rgba(248,250,252,0.55)";
        ctx.lineWidth = 1.2;
        ctx.setLineDash([3, 3]);
        ctx.beginPath();
        ctx.moveTo(cx, padT);
        ctx.lineTo(cx, padT + plotH);
        ctx.stroke();
        ctx.restore();
        if (socStart != null && hb.soc != null) {
          const cy = padT + plotH - ((hb.soc || 0) / 100) * plotH;
          ctx.fillStyle = "#a5b4fc";
          ctx.strokeStyle = "#0b1120";
          ctx.lineWidth = 2;
          ctx.beginPath();
          ctx.arc(cx, cy, 4.5, 0, Math.PI * 2);
          ctx.fill();
          ctx.stroke();
        }
      }
    }

    _bindEditHandlers(a) {
      const root = this.shadowRoot;
      const msg = root.getElementById("edit-msg");
      root.querySelectorAll(".day-pill").forEach((b) => {
        b.addEventListener("click", () => b.classList.toggle("active"));
      });
      const captureCurProf = () => {
        const prof = (this._editProfiles || [])[this._editProfIdx || 0];
        if (!prof) return;
        const days = [];
        root.querySelectorAll(".day-pill.active").forEach((b) => days.push(Number(b.dataset.day)));
        const r = this._pendingRoute || {};
        prof.name = (root.getElementById("in-prof-name")?.value || prof.name || "Skema").trim().slice(0, 32);
        prof.weeks = root.getElementById("in-prof-weeks")?.value || "all";
        prof.dest_address = (root.getElementById("in-dest")?.value || "").trim();
        prof.dest_label = r.dest_label || prof.dest_label || prof.dest_address;
        if (r.dest_lat != null) prof.dest_lat = r.dest_lat;
        if (r.dest_lon != null) prof.dest_lon = r.dest_lon;
        if (r.route_coords?.length) prof.route_coords = r.route_coords;
        if (r.duration_min != null) prof.duration_min = r.duration_min;
        prof.round_trip_km = Number(root.getElementById("in-km")?.value || 0);
        prof.days = days;
        this._editRotMode = root.getElementById("in-rot-mode")?.value || "auto_week";
      };

      root.querySelectorAll("[data-ep-idx]").forEach((b) => {
        b.addEventListener("click", () => {
          captureCurProf();
          this._editProfIdx = Number(b.dataset.epIdx);
          this._pendingRoute = null;
          this._render();
        });
      });

      root.getElementById("btn-ep-add")?.addEventListener("click", () => {
        captureCurProf();
        const list = this._editProfiles || [];
        if (list.length >= 4) return;
        if (list.length === 1 && list[0].weeks === "all") list[0].weeks = "odd";
        list.push({
          id: `p${Date.now().toString(36).slice(-4)}`,
          name: list.length === 1 ? "Skema 2 (Pendlerplads)" : `Skema ${list.length + 1}`,
          dest_address: "",
          dest_label: "",
          dest_lat: null,
          dest_lon: null,
          route_coords: [],
          duration_min: null,
          round_trip_km: 0,
          days: [0, 1, 2, 3, 4],
          weeks: list.length === 1 ? "even" : "all",
        });
        this._editProfIdx = list.length - 1;
        this._pendingRoute = null;
        this._render();
      });

      root.getElementById("btn-ep-del")?.addEventListener("click", () => {
        const list = this._editProfiles || [];
        if (list.length <= 1) return;
        list.splice(this._editProfIdx || 0, 1);
        this._editProfIdx = 0;
        this._pendingRoute = null;
        this._render();
      });

      root.getElementById("btn-cancel")?.addEventListener("click", () => {
        this._editOpen = false;
        this._editProfiles = null;
        this._pendingRoute = null;
        this._render();
      });

      const bindAC = (inputId, listId, autoCalc) => {
        const inp = root.getElementById(inputId);
        const box = root.getElementById(listId);
        if (!inp || !box) return;
        inp.addEventListener("input", () => {
          clearTimeout(this._suggestTimers[inputId]);
          const q = inp.value.trim();
          if (q.length < 3) { box.hidden = true; return; }
          this._suggestTimers[inputId] = setTimeout(async () => {
            try {
              const res = await this._callServiceWithResponse("commute_suggest", { query: q });
              const items = res.results || [];
              if (!items.length) { box.hidden = true; return; }
              box.innerHTML = items.map((it, i) => `<div class="ac-opt" data-i="${i}"><strong>${esc(it.name)}</strong><span>${esc(it.subtitle || it.label)}</span></div>`).join("");
              box.hidden = false;
              box.querySelectorAll(".ac-opt").forEach((el) => {
                el.addEventListener("mousedown", (e) => {
                  e.preventDefault();
                  const chosen = items[Number(el.dataset.i)];
                  if (chosen) {
                    inp.value = chosen.label;
                    box.hidden = true;
                    if (autoCalc) calcRoute();
                  }
                });
              });
            } catch {
              box.hidden = true;
            }
          }, 320);
        });
        inp.addEventListener("blur", () => setTimeout(() => { box.hidden = true; }, 200));
      };

      const calcRoute = async () => {
        const home = root.getElementById("in-home").value.trim();
        const dest = root.getElementById("in-dest").value.trim();
        if (!home || !dest) { msg.textContent = "Indtast både hjemmeadresse og destination."; return; }
        msg.textContent = "🔍 Beregner kørerute...";
        try {
          const res = await this._callServiceWithResponse("commute_route", { home_address: home, dest_address: dest });
          const r = res.route || {};
          if (r.round_trip_km) {
            this._pendingRoute = r;
            root.getElementById("in-km").value = r.round_trip_km;
            msg.textContent = `✅ ${r.home_label} → ${r.dest_label}: ${r.round_trip_km} km tur/retur (${r.duration_min} min hver vej). Klik Gem for at aktivere.`;
          } else {
            msg.textContent = "Kunne ikke finde ruten — prøv med postnummer eller vælg fra forslagslisten.";
          }
        } catch (err) {
          msg.textContent = `Fejl ved ruteberegning: ${err?.message || err}`;
        }
      };

      bindAC("in-home", "ac-home", false);
      bindAC("in-dest", "ac-dest", true);
      root.getElementById("btn-calc")?.addEventListener("click", calcRoute);

      root.getElementById("btn-save")?.addEventListener("click", async () => {
        const vid = a.vehicle_id || "my_ev";
        captureCurProf();
        const profs = this._editProfiles || [];
        const p0 = profs[0] || {};
        const r = this._pendingRoute || {};
        const km = Number(p0.round_trip_km || root.getElementById("in-km").value || a.round_trip_km || 0);
        if (km <= 0 && !profs.some((p) => Number(p.round_trip_km) > 0)) {
          msg.textContent = "Beregn ruten eller indtast km først.";
          return;
        }
        msg.textContent = "💾 Gemmer i EV Ledger...";
        const cmCfg = {
          enabled: root.getElementById("in-enabled").checked,
          home_address: root.getElementById("in-home").value.trim(),
          home_label: r.home_label || a.home_label || root.getElementById("in-home").value.trim(),
          home_lat: r.home_lat ?? a.home_lat ?? null,
          home_lon: r.home_lon ?? a.home_lon ?? null,
          dest_address: p0.dest_address || "",
          dest_label: p0.dest_label || p0.dest_address || "",
          dest_lat: p0.dest_lat ?? a.dest_lat ?? null,
          dest_lon: p0.dest_lon ?? a.dest_lon ?? null,
          route_coords: p0.route_coords || a.route_coords || [],
          duration_min: p0.duration_min ?? a.duration_min ?? null,
          round_trip_km: Number(p0.round_trip_km || km),
          days: p0.days || [0, 1, 2, 3, 4],
          profiles: profs,
          rotation_mode: root.getElementById("in-rot-mode")?.value || "auto_week",
          active_profile_id: a.active_profile_id || p0.id || "p1",
          wh_per_km: Number(root.getElementById("in-wh").value || 175),
          comfort_soc: Number(root.getElementById("in-comfort").value || 35),
          preheat_enabled: root.getElementById("in-preheat").checked,
        };
        try {
          await this._hass.callService("evledger_server", "save_commute", { vehicle_id: vid, commute_config: cmCfg });
          this._editOpen = false;
          this._editProfiles = null;
          this._pendingRoute = null;
          this._sig = "";
          this._render();
        } catch (err) {
          msg.textContent = `Kunne ikke gemme: ${err?.message || err}`;
        }
      });
    }

    async _mountMap(a, mapKey) {
      try {
        const L = await loadLeaflet();
        const mapEl = this.shadowRoot.getElementById("map");
        if (!mapEl) return;
        if (this._map) { try { this._map.remove(); } catch {} this._map = null; }
        const map = L.map(mapEl, { zoomControl: true, attributionControl: false });
        const satBase = L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", { maxZoom: 18 });
        const satLabels = L.tileLayer("https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}", { maxZoom: 18 });
        const satGroup = L.layerGroup([satBase, satLabels]);
        const osmLayer = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 18 });
        const darkLayer = L.tileLayer("https://{s}.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}{r}.png", { maxZoom: 18 });
        const saved = localStorage.getItem("evl_ha_map_style") || "sat";
        (saved === "osm" ? osmLayer : saved === "dark" ? darkLayer : satGroup).addTo(map);
        L.control.layers({ "🛰️ Satellit": satGroup, "🗺️ Vejkort": osmLayer, "🌑 Mørk": darkLayer }, null, { position: "topright", collapsed: true }).addTo(map);
        map.on("baselayerchange", (e) => {
          localStorage.setItem("evl_ha_map_style", e.name.includes("Vejkort") ? "osm" : e.name.includes("Mørk") ? "dark" : "sat");
        });
        L.polyline(a.route_coords, { color: "#0f172a", weight: 7.5, opacity: 0.75 }).addTo(map);
        const poly = L.polyline(a.route_coords, { color: "#38bdf8", weight: 4.5, opacity: 0.98 }).addTo(map);
        L.circleMarker(a.route_coords[0], { radius: 8, fillColor: "#38bdf8", color: "#fff", weight: 2.5, fillOpacity: 1 }).bindPopup(`🏠 ${a.home_label}`).addTo(map);
        L.circleMarker(a.route_coords[a.route_coords.length - 1], { radius: 8, fillColor: "#22c55e", color: "#fff", weight: 2.5, fillOpacity: 1 }).bindPopup(`🏢 ${a.dest_label}`).addTo(map);
        map.fitBounds(poly.getBounds(), { padding: [26, 26] });
        this._map = map;
        this._mapKey = mapKey;
        setTimeout(() => {
          if (this._map) {
            this._map.invalidateSize();
            this._map.fitBounds(poly.getBounds(), { padding: [26, 26] });
          }
        }, 250);
      } catch {
        // Ignore map load errors
      }
    }
  }

  if (!customElements.get(CARD_TAG)) {
    customElements.define(CARD_TAG, EvLedgerCommuteCard);
  }
  window.customCards = window.customCards || [];
  if (!window.customCards.some((c) => c.type === CARD_TAG)) {
    window.customCards.push({
      type: CARD_TAG,
      name: "EV Ledger Pendler- & Lade-rådgiver",
      description: "7-dages vejr-, rute- og 2-niveaus lade-rådgiver fra EV Ledger – Smart Charge.",
    });
  }
})();


/* Redesigned EV Ledger Tyre & Consumption Card (<evledger-tyre-card>) */
(() => {
  const TAG = "evledger-tyre-card";
  function esc(v) {
    return String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  function kindMeta(kind) {
    const k = String(kind || "").toLowerCase();
    if (k === "winter") return { icon: "❄️", label: "Vinterdæk", cls: "winter" };
    if (k === "all_season" || k === "allseason") return { icon: "🌦️", label: "Helårsdæk", cls: "all" };
    return { icon: "☀️", label: "Sommerdæk", cls: "summer" };
  }
  function fmtDate(iso) {
    if (!iso) return "–";
    try {
      return new Date(iso).toLocaleDateString("da-DK", { day: "numeric", month: "short", year: "numeric" });
    } catch {
      return String(iso).slice(0, 10);
    }
  }

  class EvLedgerTyreCard extends HTMLElement {
    constructor() {
      super();
      this.attachShadow({ mode: "open" });
      this._config = { entity: "sensor.my_ev_tyres" };
      this._hass = null;
      this._sig = "";
      this._addOpen = false;
    }

    setConfig(config) {
      this._config = { entity: "sensor.my_ev_tyres", ...config };
      this._sig = "";
      this._render();
    }

    set hass(hass) {
      this._hass = hass;
      if (this._addOpen) return;
      const st = hass?.states?.[this._config.entity];
      const sig = st ? `${st.state}|${st.last_updated}|${JSON.stringify(st.attributes?.sets || "")}` : "missing";
      if (sig !== this._sig) {
        this._sig = sig;
        this._render();
      }
    }

    _render() {
      const st = this._hass?.states?.[this._config.entity];
      const a = st?.attributes || {};
      const sets = Array.isArray(a.sets) ? a.sets : [];
      const active = sets.find((s) => s.active) || sets[0] || null;
      const summerSet = sets.find((s) => s.kind === "summer" && s.wh_per_km);
      const winterSet = sets.find((s) => s.kind === "winter" && s.wh_per_km);
      let diffBanner = "";
      if (summerSet && winterSet) {
        const diffPct = Math.round(((winterSet.wh_per_km - summerSet.wh_per_km) / summerSet.wh_per_km) * 100);
        diffBanner = `<div class="diff-pill">📊 Vinterdæk bruger <strong>${diffPct >= 0 ? "+" : ""}${diffPct} %</strong> ift. sommerdæk (${winterSet.wh_per_km} vs. ${summerSet.wh_per_km} Wh/km)</div>`;
      }

      const activeHtml = active ? (() => {
        const km = kindMeta(active.kind);
        return `
          <div class="hero ${km.cls}">
            <div class="hero-left">
              <div class="season-ico">${km.icon}</div>
              <div>
                <div class="active-tag">MONTERET NU · ${km.label.toUpperCase()}</div>
                <h3>${esc(active.name)}${active.rim_inch ? ` · ${active.rim_inch}"` : ""}</h3>
                <div class="muted xs">
                  ${active.mounted_since ? `Sat på ${fmtDate(active.mounted_since)}${active.mounted_odo ? ` ved ${Number(active.mounted_odo).toLocaleString("da-DK")} km` : ""}` : "Aktivt dæksæt"}
                  ${active.note ? ` · ${esc(active.note)}` : ""}
                </div>
              </div>
            </div>
            <div class="hero-kpis">
              <div class="kpi"><span>Kørt på sættet</span><strong>${Number(active.km_total || 0).toLocaleString("da-DK")} km</strong></div>
              <div class="kpi"><span>Gns. forbrug</span><strong style="color:#38bdf8">${active.wh_per_km ? `${active.wh_per_km} Wh/km` : "–"}</strong></div>
              <div class="kpi"><span>Ture / Temp</span><strong>${active.trips || 0} ture${active.avg_temp_c != null ? ` · ${active.avg_temp_c}°C` : ""}</strong></div>
            </div>
          </div>
        `;
      })() : `<div class="muted xs">Ingen dæksæt registreret endnu — klik <strong>+ Tilføj dæksæt</strong> herunder.</div>`;

      const renderTempBands = (s) => {
        const bands = Array.isArray(s?.temp_bands) ? s.temp_bands : [];
        if (!bands.length) return "";
        const maxWh = Math.max(180, ...bands.map((b) => Number(b.wh_per_km) || 0));
        const refWarm = bands[bands.length - 1]?.wh_per_km || null;
        const colors = { frost: "#60a5fa", cold: "#38bdf8", cool: "#2dd4bf", mild: "#4ade80", warm: "#facc15" };
        return `
          <div class="tb-box">
            <div class="muted xxs" style="margin-bottom:6px"><strong>🌡️ Forbrug efter udetemperatur (Wh/km)</strong></div>
            ${bands.map((b) => {
              const pct = Math.min(100, Math.round((b.wh_per_km / maxWh) * 100));
              const diff = refWarm && b.key !== bands[bands.length - 1].key ? Math.round(((b.wh_per_km - refWarm) / refWarm) * 100) : null;
              const col = colors[b.key] || "#38bdf8";
              return `
                <div class="tb-row">
                  <span class="tb-lbl">${b.icon} ${esc(b.label)}</span>
                  <div class="tb-track"><div class="tb-fill" style="width:${pct}%;background:${col}"></div></div>
                  <span class="tb-val"><strong>${b.wh_per_km} Wh/km</strong>${diff != null ? ` <small style="color:${diff > 0 ? "#fb923c" : "#4ade80"}">(${diff >= 0 ? "+" : ""}${diff}%)</small>` : ""} <small class="muted">· ${Math.round(b.km)} km</small></span>
                </div>
              `;
            }).join("")}
          </div>
        `;
      };

      const setsGrid = sets.map((s) => {
        const km = kindMeta(s.kind);
        return `
          <div class="set-card ${s.active ? "is-active" : ""}">
            <div class="set-head">
              <span><strong>${km.icon} ${esc(s.name)}</strong> <span class="muted xxs">${km.label}${s.rim_inch ? ` · ${s.rim_inch}"` : ""}</span></span>
              ${s.active
                ? `<span class="pill ok">Aktiv</span>`
                : `<button type="button" class="btn-sm" data-mount="${esc(s.id)}">🔄 Skift til</button>`}
            </div>
            <div class="set-stats">
              <div><span>Total distance</span><b>${Number(s.km_total || 0).toLocaleString("da-DK")} km</b></div>
              <div><span>Forbrug</span><b>${s.wh_per_km ? `${s.wh_per_km} Wh/km` : "–"}</b></div>
              <div><span>Energi (ture)</span><b>${s.kwh_used ? `${String(s.kwh_used).replace(".", ",")} kWh` : "–"}</b></div>
              <div><span>Gns. temp</span><b>${s.avg_temp_c != null ? `${s.avg_temp_c} °C` : "–"}</b></div>
            </div>
            ${renderTempBands(s)}
            ${s.note ? `<div class="muted xxs" style="margin-top:6px">📝 ${esc(s.note)}</div>` : ""}
          </div>
        `;
      }).join("");

      const addForm = this._addOpen ? `
        <div class="add-box">
          <div class="form-row">
            <label>Navn<input id="ty-name" placeholder="fx Sommer 18&quot; Michelin" /></label>
            <label>Type
              <select id="ty-kind">
                <option value="summer">☀️ Sommerdæk</option>
                <option value="winter">❄️ Vinterdæk</option>
                <option value="all_season">🌦️ Helårsdæk</option>
              </select>
            </label>
            <label>Tommer<input id="ty-rim" type="number" step="1" min="15" max="22" value="18" /></label>
            <label>Km før<input id="ty-km" type="number" step="100" min="0" value="0" /></label>
          </div>
          <div class="form-row">
            <label class="grow">Note (valgfri)<input id="ty-note" placeholder="fx Købt forår 2026" /></label>
            <label class="chk"><input type="checkbox" id="ty-mount" /> Montér på bilen nu</label>
          </div>
          <div class="actions">
            <button type="button" class="btn primary" id="ty-save">💾 Gem dæksæt</button>
            <button type="button" class="btn" id="ty-cancel">Annuller</button>
          </div>
          <div id="ty-msg" class="muted xxs"></div>
        </div>
      ` : "";

      const prevH = this.offsetHeight;
      if (prevH > 0) this.style.minHeight = `${prevH}px`;
      this.shadowRoot.innerHTML = `
        <style>
          :host { display: block; font-family: inherit; color: #e2e8f0; }
          .wrap { display: flex; flex-direction: column; gap: 12px; }
          .top-bar { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
          .muted { color: #94a3b8; }
          .xs { font-size: 12px; }
          .xxs { font-size: 11px; }
          .hero { display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap; padding: 14px 16px; border-radius: 14px; border: 1px solid rgba(56, 189, 248, 0.35); background: linear-gradient(135deg, rgba(56, 189, 248, 0.12), rgba(15, 23, 42, 0.65)); }
          .hero.summer { border-color: rgba(250, 204, 21, 0.4); background: linear-gradient(135deg, rgba(250, 204, 21, 0.10), rgba(15, 23, 42, 0.65)); }
          .hero-left { display: flex; align-items: center; gap: 12px; }
          .season-ico { font-size: 30px; line-height: 1; }
          .active-tag { font-size: 10px; font-weight: 700; letter-spacing: .06em; color: #7dd3fc; }
          .hero.summer .active-tag { color: #fde047; }
          .hero h3 { margin: 2px 0; font-size: 17px; color: #f8fafc; }
          .hero-kpis { display: flex; gap: 10px; flex-wrap: wrap; }
          .kpi { background: rgba(15, 23, 42, 0.6); border: 1px solid rgba(148, 163, 184, 0.16); border-radius: 10px; padding: 8px 12px; min-width: 105px; }
          .kpi span { display: block; font-size: 10.5px; color: #94a3b8; }
          .kpi strong { font-size: 15px; color: #f8fafc; }
          .diff-pill { padding: 8px 12px; border-radius: 10px; background: rgba(74, 222, 128, 0.10); border: 1px solid rgba(74, 222, 128, 0.3); font-size: 12px; }
          .sets-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 10px; }
          .set-card { padding: 12px 14px; border-radius: 12px; background: rgba(15, 23, 42, 0.55); border: 1px solid rgba(148, 163, 184, 0.16); }
          .set-card.is-active { border-color: rgba(56, 189, 248, 0.45); }
          .set-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }
          .set-stats { display: grid; grid-template-columns: repeat(2, 1fr); gap: 8px; }
          .set-stats span { display: block; font-size: 10.5px; color: #94a3b8; }
          .set-stats b { font-size: 13.5px; color: #f1f5f9; }
          .pill.ok { font-size: 10.5px; font-weight: 700; padding: 2px 8px; border-radius: 999px; background: rgba(74, 222, 128, 0.2); color: #86efac; }
          .btn, .btn-sm { border: 1px solid rgba(148, 163, 184, 0.28); background: rgba(30, 41, 59, 0.75); color: #f1f5f9; border-radius: 9px; padding: 6px 11px; font-size: 12px; font-weight: 600; cursor: pointer; }
          .btn-sm { padding: 3px 9px; font-size: 11px; }
          .btn.primary { background: linear-gradient(135deg, #0ea5e9, #22c55e); border-color: transparent; color: #052e16; }
          .add-box { padding: 12px; border-radius: 12px; background: rgba(15, 23, 42, 0.8); border: 1px solid rgba(56, 189, 248, 0.35); display: flex; flex-direction: column; gap: 10px; }
          .form-row { display: flex; flex-wrap: wrap; gap: 10px; align-items: flex-end; }
          .form-row label { display: flex; flex-direction: column; gap: 4px; font-size: 11px; color: #cbd5e1; flex: 1; min-width: 110px; }
          .form-row label.grow { flex: 2 1 200px; }
          .form-row input, .form-row select { background: rgba(30, 41, 59, 0.9); border: 1px solid rgba(148, 163, 184, 0.28); border-radius: 8px; color: #f8fafc; padding: 6px 8px; font-size: 12px; }
          .chk { flex-direction: row !important; align-items: center !important; gap: 6px !important; flex: 0 1 auto !important; }
          .actions { display: flex; gap: 8px; }
          .tb-box { margin-top: 10px; padding-top: 9px; border-top: 1px solid rgba(148, 163, 184, 0.14); display: flex; flex-direction: column; gap: 5px; }
          .tb-row { display: grid; grid-template-columns: 78px 1fr auto; align-items: center; gap: 8px; font-size: 11px; }
          .tb-lbl { color: #cbd5e1; white-space: nowrap; }
          .tb-track { height: 7px; border-radius: 999px; background: rgba(148, 163, 184, 0.16); overflow: hidden; }
          .tb-fill { height: 100%; border-radius: 999px; transition: width .3s; }
          .tb-val { color: #f1f5f9; white-space: nowrap; text-align: right; }
        </style>
        <div class="wrap">
          ${activeHtml}
          ${diffBanner}
          <div class="top-bar">
            <span class="muted xs"><strong>Dæksæt &amp; forbrug</strong>${a.odometer_km ? ` · Bilens km-stand: ${Number(a.odometer_km).toLocaleString("da-DK")} km` : ""}</span>
            <button type="button" class="btn" id="btn-add-set">${this._addOpen ? "✕ Luk" : "➕ Tilføj dæksæt"}</button>
          </div>
          ${addForm}
          <div class="sets-grid">${setsGrid}</div>
        </div>
      `;

      this.shadowRoot.getElementById("btn-add-set")?.addEventListener("click", () => {
        this._addOpen = !this._addOpen;
        this._render();
      });
      this.shadowRoot.getElementById("ty-cancel")?.addEventListener("click", () => {
        this._addOpen = false;
        this._render();
      });
      this.shadowRoot.querySelectorAll("[data-mount]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const sid = btn.dataset.mount;
          await this._hass.callService("evledger_server", "save_tyres", { action: "mount", set_id: sid });
          this._sig = "";
        });
      });
      this.shadowRoot.getElementById("ty-save")?.addEventListener("click", async () => {
        const root = this.shadowRoot;
        const name = root.getElementById("ty-name").value.trim();
        if (!name) { root.getElementById("ty-msg").textContent = "Indtast et navn til dæksættet."; return; }
        await this._hass.callService("evledger_server", "save_tyres", {
          action: "add_set",
          name,
          kind: root.getElementById("ty-kind").value,
          rim_inch: Number(root.getElementById("ty-rim").value || 18),
          km_before: Number(root.getElementById("ty-km").value || 0),
          note: root.getElementById("ty-note").value.trim() || null,
          mount_now: root.getElementById("ty-mount").checked,
        });
        this._addOpen = false;
        this._sig = "";
        this._render();
      });
    }
  }

  if (!customElements.get(TAG)) customElements.define(TAG, EvLedgerTyreCard);
})();
