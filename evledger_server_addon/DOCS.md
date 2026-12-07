# EV Ledger Server — Home Assistant Add-on

Kør hele **EV Ledger Server** direkte inde i Home Assistant (Supervisor / HAOS) — uden behov for en separat server!

## Hvad du får
- **Direkte i Home Assistants sidemenu (Ingress):** Åbn EV Ledger Web-UI direkte i HA uden at skulle åbne porte.
- **Automatisk installation af HA-integrationen (`evledger_server`):** Når `auto_install_integration: true` er slået til, kopierer add-on'et automatisk integrationen ind i `/config/custom_components/evledger_server` og forudfylder URL + API-nøgle.
- **Indbygget OCPP 1.6J-server (port `8887`)**, danske elpriser (Strømligning/Energi Data Service), solcelleoverskud, 7-dages pendler- & vejrrådgiver, samt SQLite-database gemt sikkert i `/data`.

## Sådan installerer du (3 trin)
1. Gå til **Indstillinger → Apps / Tilføjelser → Tilføjelsesbutik → ⋮ (øverst til højre) → Arkiver** og tilføj:
   `https://github.com/MRDonnii/evledger-server`
2. Find **EV Ledger Server**, klik **Installér**, og klik **Start**.
3. Efter første start har add-on'et automatisk installeret HA-integrationen:
   - Genstart Home Assistant én gang.
   - Gå til **Indstillinger → Enheder og tjenester → Tilføj integration → EV Ledger Server**.
   - URL og API-nøgle er allerede forudfyldt — klik blot **Indsend**!

## Indstillinger
- `auto_install_integration` (`true`/`false`): Installér og hold `evledger_server`-integrationen opdateret automatisk.
- `tz`: Tidszone (standard `Europe/Copenhagen`).
- `ocpp_port`: Port til OCPP 1.6J ladebokse (standard `8887`).
