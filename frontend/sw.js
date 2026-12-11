/* EV Ledger service worker: only notifications (Web Push). It caches nothing - API answers always come fresh. */
"use strict";

const SCOPE = self.registration.scope; // e.g. https://evledger.example.dk/ or …/api/hassio_ingress/<token>/

function abs(url) {
  try { return new URL(url || "./", SCOPE).href; } catch (e) { return SCOPE; }
}

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let msg = {};
  try { msg = event.data ? event.data.json() : {}; } catch (e) { msg = { body: event.data ? event.data.text() : "" }; }
  const actions = Array.isArray(msg.actions) ? msg.actions : [];
  const targets = {};
  actions.forEach((a) => { targets[a.action] = a.target || ""; });
  const opts = {
    body: msg.body || "",
    icon: abs(msg.icon || "static/icon-192.png"),
    badge: abs(msg.badge || "static/badge-72.png"),
    data: { ...(msg.data || {}), url: abs(msg.url || "./"), targets },
    actions: actions.map((a) => ({ action: a.action, title: a.title })),
  };
  if (msg.tag) { opts.tag = msg.tag; opts.renotify = true; }
  event.waitUntil(self.registration.showNotification(msg.title || "EV Ledger", opts));
});

async function openApp(url) {
  const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
  for (const c of wins) {
    if (c.url.startsWith(SCOPE)) {
      await c.focus();
      if (c.url !== url) {
        try { return await c.navigate(url); } catch (e) { c.postMessage({ type: "evl-open", url }); }
      }
      return c;
    }
  }
  return self.clients.openWindow(url);
}

self.addEventListener("notificationclick", (event) => {
  const n = event.notification;
  const data = n.data || {};
  const url = data.url || SCOPE;
  n.close();
  if (!event.action || event.action === "open") {
    event.waitUntil(openApp(url));
    return;
  }
  const target = (data.targets || {})[event.action] || "";
  event.waitUntil((async () => {
    try {
      // Uses the logged-in session (cookie). Without it the app opens and asks before doing anything.
      const r = await fetch(abs("api/push/action"), {
        method: "POST",
        credentials: "include",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: event.action, target }),
      });
      if (r.ok) {
        await self.registration.showNotification("EV Ledger", {
          body: "Klaret.", icon: abs("static/icon-192.png"), badge: abs("static/badge-72.png"),
          tag: n.tag || "evl-action", data: { url },
        });
        return;
      }
    } catch (e) { /* offline or not logged in: fall through to the app */ }
    const u = new URL(url);
    u.searchParams.set("push_action", event.action);
    if (target) u.searchParams.set("push_target", target);
    await openApp(u.href);
  })());
});
