# EV Ledger Server – regler for udvikling

## Ladesikkerhed (kan ikke forhandles)

Bilen skal altid kunne lade færdig. Det går forud for alle nye funktioner.

1. **Hver ny funktion skal vurderes:** kan den forhindre bilen i at lade færdig? Hvis ja, laves den om, før den kommer ind.
2. **En Tesla går i kabelfejl** af for mange start/stop, ændringer af ladestrømmen eller autorisering/afautorisering på kort tid. Det må aldrig ske (det skete 7. og 9. december 2026).
3. **Ladestrømmen må kun ændres af planen:** fuld strøm, eller en nedsat strøm som planen udtrykkeligt har valgt for en periode, og fuld strøm igen bagefter. Aldrig efter hvad bilen trækker, aldrig "tilpasning". Beskyttelse af hovedsikringen er en indstilling, som er slået fra som standard.
4. **Start og stop kun ved planens vindueskanter.** Én start, når et planlagt ladevindue begynder, og ét stop, når det slutter (eller når målet er nået – helst lader vi bilen stoppe selv ved sin ladegrænse). Aldrig reaktivt: ingen ny start, fordi effekten er 0, intet stop/start ved fejl, ingen gentagelse, hvis en start "ikke tog". Tog starten ikke, får brugeren besked – der prøves ikke igen. Ingen eskalering (stop+autoriser, 10001 osv.).
5. **Planen skal have så få vinduer som muligt.** Vinduer med et kort eller billigt hul imellem slås sammen (indstillingerne `plan_merge_gap_min`, standard 60 min, og `plan_merge_max_kr`, standard 10 kr), så en normal nat er ét sammenhængende vindue. Loggen viser, hvor mange start/stop planen giver.
6. **Brugerens egne "Lad nu" og "Stop" er tilladt**, men går også gennem governoren. Governorens grænser (6 pr. 30 min, 2 pr. 5 min) er kun en nødbremse – normal drift må aldrig komme i nærheden af dem.
7. **Ingen kommandoer, mens laderen er offline, eller data er gamle** (efter netudfald ventes på friske data).
8. **Fejl → giv brugeren besked (én gang), hamr ikke løs.** Beskeder på almindeligt dansk med ikon og farve.
9. **Alle kommandoer til lader og bil går gennem `CommandGovernor`** (`backend/core/governor.py`) via `ChargingEngine._charger_cmd` og `ChargingEngine.send_vehicle_command`. Ingen anden kode må kalde driverne direkte; `tests/test_governor.py` tjekker det.
10. **Alt, der rører ladningen, skal have tests** for punkterne ovenfor (se `tests/test_safe_start.py` og `tests/test_governor.py`), og hele testsuiten skal være grøn før udgivelse.

Hændelsesloggen (`/data/logs/events.jsonl`, siden `/log`) skal vise hver kommando med grund og resultat.
