# EV Ledger – Smart Charge — Home Assistant Add-on

Kør hele **EV Ledger – Smart Charge** direkte inde i Home Assistant (Supervisor / HAOS) — uden behov for en separat server!

## Hvad du får
- **Direkte i Home Assistants sidemenu (Ingress):** Åbn EV Ledger Web-UI direkte i HA uden at skulle åbne porte.
- **Automatisk installation af HA-integrationen (`evledger_server`):** Når `auto_install_integration: true` er slået til, kopierer add-on'et automatisk integrationen ind i `/config/custom_components/evledger_server` og forudfylder URL + API-nøgle.
- **Indbygget OCPP 1.6J-server (port `8887`)**, danske elpriser (Strømligning/Energi Data Service), solcelleoverskud, 7-dages pendler- & vejrrådgiver, samt SQLite-database gemt sikkert i `/data`.

## Sådan installerer du (3 trin)
1. Gå til **Indstillinger → Apps / Tilføjelser → Tilføjelsesbutik → ⋮ (øverst til højre) → Arkiver** og tilføj:
   `https://github.com/MRDonnii/evledger-server`
2. Find **EV Ledger – Smart Charge**, klik **Installér**, og klik **Start**.
3. Efter første start har add-on'et automatisk installeret HA-integrationen:
   - Genstart Home Assistant én gang.
   - Gå til **Indstillinger → Enheder og tjenester → Tilføj integration → EV Ledger – Smart Charge**.
   - URL og API-nøgle er allerede forudfyldt — klik blot **Indsend**!

## Indstillinger
- `auto_install_integration` (`true`/`false`): Installér og hold `evledger_server`-integrationen opdateret automatisk.
- `tz`: Tidszone (standard `Europe/Copenhagen`).
- `ocpp_port`: Port til OCPP 1.6J ladebokse (standard `8887`).

## Fjernadgang med Tailscale (valgfri)

EV Ledger kan selv gøres tilgængelig hjemmefra via Tailscale – uden at åbne porte i routeren.
Kun dine egne enheder på dit Tailscale-net kan nå EV Ledger. Telefonen skal have Tailscale-appen tændt.

1. Indstillinger → 🌐 Fjernadgang → **Log på Tailscale**. Mangler Tailscale i installationen, henter EV Ledger det selv.
2. Tryk på login-linket og log på med din Tailscale-konto.
3. Kopiér adressen (https://evledger.<dit-net>.ts.net) og åbn den på telefonen.

Er HTTPS ikke slået til på dit Tailscale-net, viser siden en knap, der gør det. Alternativt: login.tailscale.com → DNS → **HTTPS Certificates** → Enable.
"Slå fra" stopper Tailscale; "Log ud og glem" fjerner også login fra EV Ledger.
