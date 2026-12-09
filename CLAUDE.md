# EV Ledger Server – regler for udvikling

## Ladesikkerhed (kan ikke forhandles)

Bilen skal altid kunne lade færdig. Det går forud for alle nye funktioner.

1. **Hver ny funktion skal vurderes:** kan den forhindre bilen i at lade færdig? Hvis ja, laves den om, før den kommer ind.
2. **En Tesla går i kabelfejl** af for mange start/stop, ændringer af ladestrømmen eller autorisering/afautorisering på kort tid. Det må aldrig ske (det skete 7. og 9. december 2026).
3. **Ladestrømmen må kun ændres af planen:** fuld strøm, eller en nedsat strøm som planen udtrykkeligt har valgt for en periode, og fuld strøm igen bagefter. Aldrig efter hvad bilen trækker, aldrig "tilpasning". Beskyttelse af hovedsikringen er en indstilling, som er slået fra som standard.
4. **Én kommando pr. tilstandsskift.** Ingen genforsøgs-løkker, ingen eskalering (stop+autoriser, 10001 osv.).
5. **Ingen kommandoer, mens laderen er offline, eller data er gamle** (efter netudfald ventes på friske data).
6. **Fejl → giv brugeren besked (én gang), hamr ikke løs.** Beskeder på almindeligt dansk med ikon og farve.
7. **Alle kommandoer til lader og bil går gennem `CommandGovernor`** (`backend/core/governor.py`) via `ChargingEngine._charger_cmd` og `ChargingEngine.send_vehicle_command`. Ingen anden kode må kalde driverne direkte; `tests/test_governor.py` tjekker det.
8. **Alt, der rører ladningen, skal have tests** for punkterne ovenfor (se `tests/test_safe_start.py` og `tests/test_governor.py`), og hele testsuiten skal være grøn før udgivelse.

Hændelsesloggen (`/data/logs/events.jsonl`, siden `/log`) skal vise hver kommando med grund og resultat.
