# ⚡ EV Ledger – Smart Charge

**Selvstændig, smart EV-ladeplatform** — kør den enten **direkte i Home Assistant som Add-on** (uden separat server) eller i **Docker / Unraid**.

> **Status:** Offentlig Beta (`v0.28.0-beta.1`)

## ✨ Højdepunkter
- **Smart beslutningsmotor (EVCC+):**
  - **Lade-strategier:** *Daglig klar-tid*, **🛡️ Uge-Tryg** (venter automatisk til ugens billigste nat mens batteriet holder sig ≥ 35 %) og **⭐ Uge-Billigst** (venter til ugens allerbilligste periode ned til nød-minimum).
  - **🚨 Nød-minimum (`min_soc`):** Lader straks med fuld styrke uanset elpris, hvis batteriet er under minimumsgrænsen.
  - **💸 Prisloft ("Lad altid under X kr/kWh"):** Udnyt negativ eller ultra-billig strøm automatisk.
  - **🚀 Engangs-langtur:** Overtrumf midlertidigt ugeplanen for en bestemt dato/tid og mål-SoC (nulstilles automatisk bagefter).
  - **📅 Individuelt ugeskema:** Forskellige klar-tider og mål-SoC pr. ugedag.
- **✅ "Bilen er færdig"-rapport:** Når ladningen er færdig, vises forløbet lige under bilen: hvornår den ladede, kWh, pris, gennemsnitspris og hvad det sparede at vente på billig strøm. Den står der, så længe stikket sidder i, og 10 minutter efter. I Home Assistant som `binary_sensor.<bil>_charge_report` med hele rapporten som attributter.
- **7-dages pendler- & vejrrådgiver:** Selvlærende `Wh/km`-temperaturkurve ud fra dine egne ture + Open-Meteo 7-dages vejrudsigt + estimeret ladepris i kr.
- **Danske elpriser & 15-min blokke:** Indbygget Strømligning & Energi Data Service (spot + nettarif + elafgift + moms).
- **Solcelleoverskud & hovedsikringsbeskyttelse:** Dynamisk strømstyring (6–32 A), L1/L2/L3 sikringsvagt (fx Shelly Pro 3EM) og husbatteri-lås.
- **Multi-mærke & batteripleje:** 120+ bilmodeller, automatisk **LFP 100 %-kalibrering** og NMC top-off, indbygget **OCPP 1.6J-server (port `8887`)**, Zaptec, go-e m.fl.
- **SQLite-database med automatisk daglig backup:** WAL-sikker online backup (14 dages historik) + 1-kliks `.zip`-download.

---

## 🏠 Installation i Home Assistant (Add-on — ingen ekstern server nødvendig)

1. I Home Assistant: Gå til **Indstillinger → Apps / Tilføjelser → Tilføjelsesbutik → ⋮ (øverst til højre) → Arkiver**.
2. Tilføj repository-URL:
   ```
   https://github.com/MRDonnii/evledger-server
   ```
3. Find **EV Ledger – Smart Charge**, klik **Installér** og **Start**.
4. **Automatisk HA-integration:** Ved første start kopierer add-on'et automatisk `evledger_server`-integrationen ind i `/config/custom_components/evledger_server` og forudfylder URL + API-nøgle:
   - Genstart Home Assistant én gang.
   - Gå til **Indstillinger → Enheder og tjenester → Tilføj integration → EV Ledger – Smart Charge** og klik **Indsend**.
5. Åbn **EV Ledger** direkte fra Home Assistants venstre sidemenu (Ingress).

---

## 🐳 Installation i Docker / Unraid

### Docker Compose
```yaml
services:
  evledger-server:
    image: ghcr.io/mrdonnii/evledger-server:latest
    container_name: evledger-server
    restart: unless-stopped
    ports:
      - "8780:8780"
      - "8887:8887"
    volumes:
      - ./data:/data
    environment:
      - TZ=Europe/Copenhagen
```

### Unraid
- **Repository:** `ghcr.io/mrdonnii/evledger-server:latest`
- **Porte:** `8780` (Web-UI/API) og `8887` (OCPP 1.6J)
- **Volume:** `/mnt/user/appdata/evledger-server` → `/data`
- **Environment:** `TZ=Europe/Copenhagen`
- **WebUI:** `http://[IP]:[PORT:8780]/`
- **Icon:** `https://raw.githubusercontent.com/MRDonnii/evledger-server/main/frontend/icon.png`

For at koble Home Assistant til en ekstern Docker/Unraid-instans kopieres mappen `ha_custom_component/evledger_server/` til `/config/custom_components/evledger_server/` i Home Assistant, hvorefter **EV Ledger – Smart Charge** tilføjes under *Enheder og tjenester* med server-URL og API-nøgle (oprettes under *Indstillinger* i EV Ledger).
