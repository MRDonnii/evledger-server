#!/usr/bin/env python3
"""EV Ledger MCP-server (stdio) til AI-agenter: Antigravity, Codex, Claude Code m.fl.

Kun standardbibliotek. Taler med EV Ledgers skrivebeskyttede agent-endpoints (/api/agent/*).

Miljøvariabler:
  EVLEDGER_URL      fx http://192.168.1.50:8780
  EVLEDGER_API_KEY  API-nøgle med rollen "agent" (Indstillinger → API-nøgler)

Brug som MCP-server:   python3 evledger_mcp.py
Brug som CLI (test):   python3 evledger_mcp.py --cli overview|diagnostics|sessions|logs|health
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

PROTOCOL = "2024-11-05"
TOOLS = {
    "evledger_overview": ("Samlet status: biler (SoC, tilsluttet, plan, telemetri), ladere, sol/net, elpris og seneste sessioner.",
                          "/api/agent/overview", {"limit": "integer"}),
    "evledger_diagnostics": ("Selvtjek: hængende kørselsstatus, manglende batteri% på sessioner, falsk solandel, dry-run, gammel tilstand.",
                             "/api/agent/diagnostics", {}),
    "evledger_sessions": ("Seneste ladesessioner med kWh, pris, solandel og start/slut-batteri%.",
                          "/api/agent/sessions", {"limit": "integer"}),
    "evledger_logs": ("Seneste advarsler/fejl fra serveren (level: WARNING|ERROR).",
                      "/api/agent/logs", {"limit": "integer", "level": "string"}),
    "evledger_health": ("Er serveren oppe? Version, OCPP, HA-forbindelse.", "/api/health", {}),
}


def call_api(path: str, params: dict | None = None) -> object:
    base = os.environ.get("EVLEDGER_URL", "").rstrip("/")
    key = os.environ.get("EVLEDGER_API_KEY", "")
    if not base:
        raise RuntimeError("EVLEDGER_URL er ikke sat")
    if not key and path != "/api/health":
        raise RuntimeError("EVLEDGER_API_KEY er ikke sat (opret en agent-nøgle i EV Ledger → Indstillinger)")
    query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v not in (None, "")})
    req = urllib.request.Request(f"{base}{path}{'?' + query if query else ''}", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raise RuntimeError(f"EV Ledger svarede HTTP {err.code}: {err.read().decode('utf-8', 'replace')[:300]}") from err
    except urllib.error.URLError as err:
        raise RuntimeError(f"Kunne ikke nå EV Ledger: {err.reason}") from err


def run_tool(name: str, args: dict) -> str:
    if name not in TOOLS:
        raise RuntimeError(f"Ukendt værktøj: {name}")
    _, path, schema = TOOLS[name]
    params = {k: args[k] for k in schema if k in args}
    return json.dumps(call_api(path, params), ensure_ascii=False, indent=2)


def tool_list() -> list[dict]:
    out = []
    for name, (desc, _, schema) in TOOLS.items():
        out.append({
            "name": name,
            "description": desc,
            "inputSchema": {"type": "object", "properties": {k: {"type": t} for k, t in schema.items()}},
            "annotations": {"readOnlyHint": True},
        })
    return out


def handle(msg: dict) -> dict | None:
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
            "serverInfo": {"name": "evledger", "version": "1.0.0"}}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": tool_list()}}
    if method == "tools/call":
        params = msg.get("params") or {}
        try:
            text, is_err = run_tool(params.get("name", ""), params.get("arguments") or {}), False
        except Exception as err:  # noqa: BLE001
            text, is_err = str(err), True
        return {"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}], "isError": is_err}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if mid is None:  # notifications (fx notifications/initialized) skal ikke have svar
        return None
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Ukendt metode: {method}"}}


def main() -> int:
    if len(sys.argv) >= 3 and sys.argv[1] == "--cli":
        name = sys.argv[2] if sys.argv[2].startswith("evledger_") else f"evledger_{sys.argv[2]}"
        try:
            print(run_tool(name, {}))
            return 0
        except Exception as err:  # noqa: BLE001
            print(f"FEJL: {err}", file=sys.stderr)
            return 1
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            reply = handle(json.loads(line))
        except Exception as err:  # noqa: BLE001
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(err)}}
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
