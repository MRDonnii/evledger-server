#!/usr/bin/env bash
set -euo pipefail

OPTIONS_FILE="/data/options.json"
AUTO_INSTALL="true"
TZ_VAL="${TZ:-Europe/Copenhagen}"
OCPP_PORT_VAL="8887"

if [ -f "$OPTIONS_FILE" ]; then
  eval "$(python3 -c '
import json
d = json.load(open("/data/options.json"))
print(f"AUTO_INSTALL={str(d.get(\"auto_install_integration\", True)).lower()}")
print(f"TZ_VAL={d.get(\"tz\", \"Europe/Copenhagen\")!r}")
print(f"OCPP_PORT_VAL={int(d.get(\"ocpp_port\", 8887))}")
')"
fi

export TZ="$TZ_VAL"
export EVLEDGER_DATA_DIR="/data"
export EVLEDGER_OCPP_PORT="$OCPP_PORT_VAL"

# Auto-install / update HA custom integration + pre-provision local API key
if [ "$AUTO_INSTALL" = "true" ] && [ -d "/homeassistant" ]; then
  SRC_COMP="/app/ha_custom_component/evledger_server"
  DST_COMP="/homeassistant/custom_components/evledger_server"
  if [ -d "$SRC_COMP" ]; then
    NEED_COPY="false"
    FIRST_INSTALL="false"
    if [ ! -f "$DST_COMP/manifest.json" ]; then
      NEED_COPY="true"
      FIRST_INSTALL="true"
    else
      SRC_VER="$(python3 -c "import json; print(json.load(open('$SRC_COMP/manifest.json')).get('version',''))")"
      DST_VER="$(python3 -c "import json; print(json.load(open('$DST_COMP/manifest.json')).get('version',''))")"
      if [ "$SRC_VER" != "$DST_VER" ]; then
        NEED_COPY="true"
      fi
    fi

    if [ "$NEED_COPY" = "true" ]; then
      echo "[EV Ledger Add-on] Installerer/opdaterer HA-integration i $DST_COMP..."
      mkdir -p /homeassistant/custom_components
      rm -rf "$DST_COMP"
      cp -r "$SRC_COMP" "$DST_COMP"

      # Send a friendly Home Assistant persistent notification via Supervisor API
      if [ -n "${SUPERVISOR_TOKEN:-}" ]; then
        TITLE="EV Ledger – Smart Charge: integration installeret"
        if [ "$FIRST_INSTALL" = "true" ]; then
          MSG="EV Ledger – Smart Charge Add-on har automatisk installeret **evledger_server**-integrationen i Home Assistant. Genstart Home Assistant én gang, og gå derefter til **Indstillinger → Enheder og tjenester → Tilføj integration → EV Ledger – Smart Charge** (URL og API-nøgle er allerede forudfyldt!)."
        else
          MSG="EV Ledger-integrationen er automatisk opdateret til nyeste version. Genstart Home Assistant for at aktivere opdateringen."
        fi
        python3 -c "
import os, json, urllib.request
req = urllib.request.Request(
    'http://supervisor/core/api/services/persistent_notification/create',
    data=json.dumps({'title': '$TITLE', 'message': '''$MSG''', 'notification_id': 'evledger_addon_install'}).encode(),
    headers={'Authorization': f'Bearer {os.environ[\"SUPERVISOR_TOKEN\"]}', 'Content-Type': 'application/json'},
)
try:
    urllib.request.urlopen(req, timeout=5)
except Exception as e:
    print('[EV Ledger Add-on] Kunne ikke sende HA-notifikation:', e)
"
      fi
    fi
  fi

  # Pre-provision an internal API key for 1-click Config Flow setup
  python3 -c '
import json, os, socket
from pathlib import Path
from backend.db import Database
from backend.auth import AuthManager

db = Database("/data/evledger.db")
auth = AuthManager(db)
addon_file = Path("/homeassistant/.evledger_addon.json")
if not addon_file.is_file():
    existing_keys = auth.list_api_keys()
    raw_key = None
    if not existing_keys:
        created = auth.create_api_key("Home Assistant Add-on (auto)", role="admin")
        raw_key = created.get("api_key") or created.get("raw_key") or created.get("key")
    if raw_key:
        # Inside HA Supervisor Docker network, hostname is the addon hostname
        host = socket.gethostname()
        addon_file.write_text(json.dumps({
            "url": f"http://{host}:8780",
            "api_key": raw_key,
        }, indent=2), encoding="utf-8")
        print("[EV Ledger Add-on] Forudfyldt URL + API-nøgle skrevet til /homeassistant/.evledger_addon.json")
' || true
fi

echo "[EV Ledger Add-on] Starter EV Ledger – Smart Charge på port 8780 (OCPP på $OCPP_PORT_VAL)..."
exec uvicorn backend.app:app --host 0.0.0.0 --port 8780
