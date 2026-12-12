# AI-agenter og EV Ledger – Smart Charge (skrivebeskyttet adgang)

EV Ledger kan give AI-agenter — Antigravity, Codex, Claude Code m.fl. — en **sikker, skrivebeskyttet** vej ind,
så de kan se status, sessioner, selvtjek og fejllog uden at have Docker-/SSH-adgang og uden at kunne ændre noget.

## 1. Opret en agent-nøgle (administrator)

EV Ledger → **Indstillinger → API-nøgler** → navn (fx `Claude`) → rolle **Agent – kun læsning** → *Opret nøgle*.
Nøglen (`evl_…`) vises kun én gang. Lav én nøgle pr. agent, så de kan tilbagekaldes enkeltvis (knappen *Fjern*).

**Hvad en agent-nøgle kan:** `GET /api/agent/overview`, `/api/agent/sessions`, `/api/agent/diagnostics`,
`/api/agent/logs`, `/api/health`, `/api/auth/me`.
**Hvad den aldrig kan:** styre biler/ladere, ændre indstillinger, se Tesla-/HA-tokens, hente backup, oprette/slette noget.
Alt andet svarer `403`. Svarene er whitelistet, så hemmeligheder aldrig udleveres.

## 2. MCP-server (virker i alle tre)

`scripts/evledger_mcp.py` er en lille MCP-server (kun Python-standardbibliotek). Værktøjer:
`evledger_overview`, `evledger_diagnostics`, `evledger_sessions`, `evledger_logs`, `evledger_health` (alle `readOnly`).

Miljøvariabler: `EVLEDGER_URL` (fx `http://<server>:8780`) og `EVLEDGER_API_KEY`.

Test uden agent:

```bash
EVLEDGER_URL=http://<server>:8780 EVLEDGER_API_KEY=evl_… python3 scripts/evledger_mcp.py --cli diagnostics
```

### Claude Code

```bash
claude mcp add evledger -e EVLEDGER_URL=http://<server>:8780 -e EVLEDGER_API_KEY=evl_… -- python3 /sti/til/scripts/evledger_mcp.py
```

### Codex (`~/.codex/config.toml`)

```toml
[mcp_servers.evledger]
command = "python3"
args = ["/sti/til/scripts/evledger_mcp.py"]
env = { EVLEDGER_URL = "http://<server>:8780", EVLEDGER_API_KEY = "evl_…" }
```

### Antigravity

Tilføj en MCP-server med samme `command`/`args`/`env` som ovenfor.

Flere EV Ledger-servere (fx familie)? Registrér serveren flere gange under forskellige navne
(`evledger-hjem`, `evledger-familie`), hver med sin egen URL og nøgle.

## 3. Uden MCP (almindeligt HTTP)

```bash
curl -H "Authorization: Bearer evl_…" http://<server>:8780/api/agent/overview
```

`/api/agent/diagnostics` fanger de fejl vi har set i drift: bil der står som kørende men er tilsluttet,
klima tændt på sovende bil, sessioner uden batteriprocent, solandel uden solceller, dry-run slået til
og en ladeservice der ikke er opdateret.
