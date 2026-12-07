# Home Assistant Dashboard & Custom Cards til EV Ledger Server

Denne mappe indeholder alt, hvad du skal bruge for at koble **EV Ledger Server** (Docker) sammen med **Home Assistant** — inkl. custom Lovelace-kort og et komplet, kopiér-klart dashboard.

## Sådan hænger de 3 dele sammen

1. **EV Ledger Server (Docker)** — *hjernen* (`docker-compose.yml`, port `8780`):
   - Kører 100 % selvstændigt på fx Unraid, Synology, Proxmox eller Raspberry Pi.
   - Henter elpriser/tariffer (Strømligning), poller bil (Tesla Owner/Fleet) og styrer ladeboks (Zaptec, Easee, OCPP m.fl.) samt 7.000+ danske AFIR-ladestandere — **også selvom Home Assistant er nede**.
2. **Home Assistant Bridge-integration** (`ha_custom_component/evledger_server/`):
   - Kopiér mappen `ha_custom_component/evledger_server` til `/config/custom_components/evledger_server` i Home Assistant og genstart HA.
   - Tilføj integrationen **EV Ledger Server** under *Indstillinger → Enheder og tjenester*, peg på `http://<SERVER-IP>:8780` og indsæt API-nøglen fra EV Ledger Web-UI (*Indstillinger → Home Assistant & API*).
   - Opretter automatisk sensorer, ladetilstande, GPS `device_tracker`, Tesla Fleet-styring (`lock`, `climate`, `switch`, `number`, `button`) og **native HA-opdateringer** for både Docker og HA-integrationen.
3. **Home Assistant Dashboard & Kort** (`ha_dashboard/`):
   - Kopiér `ha_dashboard/evledger-commute-card/` til `/config/www/evledger-commute-card/`.
   - Tilføj ressourcen i Home Assistant (*Indstillinger → Dashboards → ⋮ → Ressourcer*):
     - **URL:** `/local/evledger-commute-card/evledger-commute-card.js`
     - **Type:** `JavaScript-modul`
   - Kopiér indholdet af [`dashboard-example.yaml`](./dashboard-example.yaml) ind i et nyt dashboard i Home Assistant (rå konfigurationseditor), og erstat `my_ev` / `my_charger` med dine egne entitetnavne.

## Valgfri Tesla Premium-visning
Hvis du bruger pakken `ha-smart-home-cards` (`custom:th-tesla-premium-card`), understøtter den også direkte alle `evledger_server`-entiteter (inkl. `evledger-commute-card`, live strømflow Bil ← Ladeboks ← Elnet/Solceller/Batteri og bilstyring).
