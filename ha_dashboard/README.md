# Home Assistant Dashboard & Custom Cards til EV Ledger – Smart Charge

Denne mappe indeholder alt, hvad du skal bruge for at koble **EV Ledger – Smart Charge** (Docker) sammen med **Home Assistant** — inkl. custom Lovelace-kort og et komplet, kopiér-klart dashboard.

## Sådan hænger de 3 dele sammen

1. **EV Ledger – Smart Charge (Docker)** — *hjernen* (`docker-compose.yml`, port `8780`):
   - Kører 100 % selvstændigt på fx Unraid, Synology, Proxmox eller Raspberry Pi.
   - Henter elpriser/tariffer (Strømligning), poller bil (Tesla Owner/Fleet) og styrer ladeboks (Zaptec, Easee, OCPP m.fl.) samt 7.000+ danske AFIR-ladestandere — **også selvom Home Assistant er nede**.
2. **Home Assistant Bridge-integration** (`ha_custom_component/evledger_server/`):
   - Kopiér mappen `ha_custom_component/evledger_server` til `/config/custom_components/evledger_server` i Home Assistant og genstart HA.
   - Tilføj integrationen **EV Ledger – Smart Charge** under *Indstillinger → Enheder og tjenester*, peg på `http://<SERVER-IP>:8780` og indsæt API-nøglen fra EV Ledger Web-UI (*Indstillinger → Home Assistant & API*).
   - Opretter automatisk sensorer, ladetilstande, GPS `device_tracker`, Tesla Fleet-styring (`lock`, `climate`, `switch`, `number`, `button`) og **native HA-opdateringer** for både Docker og HA-integrationen.
3. **Home Assistant Dashboard & Kort** (`ha_dashboard/`):
   - Kopiér `ha_dashboard/evledger-commute-card/` til `/config/www/evledger-commute-card/`.
   - Kopiér `ha_dashboard/ha-smart-home-cards/` til `/config/www/ha-smart-home-cards/` (indeholder `custom:th-tesla-premium-card` med bilvisning, strømflow og styring).
   - Tilføj begge ressourcer i Home Assistant (*Indstillinger → Dashboards → ⋮ → Ressourcer*):
     - `/local/evledger-commute-card/evledger-commute-card.js` (`JavaScript-modul`)
     - `/local/ha-smart-home-cards/ha-smart-home-cards.js` (`JavaScript-modul`)
   - Vælg én af de færdige dashboard-skabeloner i rå konfigurationseditor (erstat `my_ev` / `my_charger` med dine egne entitetnavne):
     - [`tesla-front-card-example.yaml`](./tesla-front-card-example.yaml) — **Forsidekort + Pop-up** (`custom:th-tesla-front-card`)
     - [`price-graph-example.yaml`](./price-graph-example.yaml) — **Elpris-graf med ladeoverlay & Sparetilstand** (`custom:th-electricity-price-card`)
     - [`tesla-premium-dashboard.yaml`](./tesla-premium-dashboard.yaml) — **Komplet Tesla Premium-side** (`custom:th-tesla-premium-card`, samme opsætning som min Tesla-side i HA)
     - [`dashboard-example.yaml`](./dashboard-example.yaml) — Standard EV Ledger-dashboard med pendlerkort, bilstyring, GPS-kort og 1-klik opdateringer.

> **Bemærk om `ha-smart-home-cards.js`:** Hvis du allerede har installeret **Smart Home Cards** via HACS, må du **ikke** også tilføje `ha_dashboard/ha-smart-home-cards/ha-smart-home-cards.js` som manuel Lovelace-ressource — det giver `customElements.define`-konflikt, da elementerne så forsøges registreret to gange. Brug kun én af delene.
