// Pull to refresh for the installed app (iOS/Android home-screen apps have no browser pull-to-refresh).
// Pull down from the very top of the page and let go: the main page reloads its data, other pages reload.
(function () {
  if (!("ontouchstart" in window)) return;
  const THRESHOLD = 70;   // px of pull needed
  const MAX = 110;        // px the indicator can travel
  let startY = null, pull = 0, busy = false;

  const pill = document.createElement("div");
  pill.setAttribute("aria-hidden", "true");
  pill.style.cssText = "position:fixed;left:50%;top:calc(env(safe-area-inset-top, 0px) + 6px);z-index:9999;" +
    "transform:translate(-50%,-60px);transition:transform .2s ease,opacity .2s ease;opacity:0;pointer-events:none;" +
    "padding:7px 14px;border-radius:999px;font:600 13px system-ui,-apple-system,sans-serif;" +
    "background:var(--card, #1b2333);color:var(--accent, #6ee7a8);border:1px solid var(--line, rgba(255,255,255,.12));" +
    "box-shadow:0 6px 18px rgba(0,0,0,.25)";
  document.addEventListener("DOMContentLoaded", () => document.body.appendChild(pill));

  const atTop = () => (window.scrollY || document.documentElement.scrollTop || 0) <= 0;
  const blocked = (el) => !!(el && el.closest && el.closest(
    "input,textarea,select,[contenteditable],.range-slider,.leaflet-container,.maplibregl-map,canvas,.modal.open,dialog[open],.evl-pop,#pop-backdrop"));
  // An inner box that is scrolled down should scroll, not refresh.
  const innerScrolled = (el) => {
    for (let n = el; n && n !== document.body; n = n.parentElement) {
      if (n.scrollTop > 0 && n.scrollHeight > n.clientHeight) return true;
    }
    return false;
  };

  function show(px, text) {
    pill.textContent = text;
    pill.style.opacity = px > 10 ? "1" : "0";
    pill.style.transform = `translate(-50%, ${Math.min(px, MAX) - 50}px)`;
  }

  document.addEventListener("touchstart", (e) => {
    if (busy || e.touches.length !== 1 || !atTop() || blocked(e.target) || innerScrolled(e.target)) { startY = null; return; }
    startY = e.touches[0].clientY; pull = 0;
  }, { passive: true });

  document.addEventListener("touchmove", (e) => {
    if (startY === null) return;
    pull = (e.touches[0].clientY - startY) * 0.55;
    if (pull <= 0 || !atTop()) { show(0, ""); return; }
    show(pull, pull >= THRESHOLD ? "↻ Slip for at opdatere" : "↓ Træk for at opdatere");
  }, { passive: true });

  document.addEventListener("touchend", async () => {
    if (startY === null) return;
    startY = null;
    if (pull < THRESHOLD) { show(0, ""); return; }
    busy = true;
    show(THRESHOLD, "Opdaterer …");
    try {
      if (typeof window.refreshAll === "function") { await window.refreshAll(); }
      else { location.reload(); return; }
      show(THRESHOLD, "✓ Opdateret");
    } catch (_) {
      location.reload(); return;
    }
    setTimeout(() => { show(0, ""); busy = false; }, 700);
  }, { passive: true });
})();
