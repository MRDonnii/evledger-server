"""Command governor: the one gate every charger and car command passes through.

A Tesla goes into a charging/cable fault when it gets too many start/stops, current changes or
authorise/deauthorise in a short time (7 and 9 Dec 2026). No plan, watchdog, retry or user button may cause
that, so the limits live here, in one place, and not in each caller. No Home Assistant or driver imports, so it
can be unit tested on its own.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable

# Commands that start or stop energy flowing to the car (charger or car side).
START_COMMANDS = frozenset({"start", "authorize", "authorizecharge", "resume", "charge_start", "remote_start"})
STOP_COMMANDS = frozenset({"stop", "deauthorize", "charge_stop", "remote_stop"})
# Commands that reboot the charger (a running charge is interrupted). They count as a start/stop, and at most one
# reboot per charger every RESTART_COOLDOWN_S – from the user or from the automatic restart on a charger fault.
RESTART_COMMANDS = frozenset({"restart", "firmware_update"})
TOGGLE_COMMANDS = START_COMMANDS | STOP_COMMANDS | RESTART_COMMANDS
# Commands that change how much current the car gets.
CURRENT_COMMANDS = frozenset({"set_current", "set_phases", "set_charging_amps"})

TOGGLE_WINDOWS = ((30 * 60, 6), (5 * 60, 2))  # at most 6 per 30 min and 2 per 5 min
TOGGLE_MIN_SPACING_S = 20.0      # between any two start/stop commands
SAME_TOGGLE_COOLDOWN_S = 120.0   # the same start (or stop) again
OPPOSITE_COOLDOWN_S = 120.0      # start right after a stop, or the other way round
CURRENT_MIN_SPACING_S = 60.0     # between two current changes
SAME_VALUE_COOLDOWN_S = 600.0    # the same current/limit value again
OTHER_REPEAT_S = 10.0            # any other identical command (e.g. a button pressed twice)
RESTART_COOLDOWN_S = 1800.0      # at most one charger reboot per 30 min


@dataclass
class Decision:
    allowed: bool
    reason: str = ""
    rule: str = ""


@dataclass
class _History:
    sent: deque = field(default_factory=lambda: deque(maxlen=200))  # (ts, command, value)
    online: bool = False  # a charger is unknown until the engine has seen fresh data from it
    fresh: bool = False


class CommandGovernor:
    def __init__(self, clock: Callable[[], float] | None = None) -> None:
        self.clock = clock or time.time
        self._targets: dict[str, _History] = {}

    # ------------------------------------------------------------------ state
    def _h(self, target: str) -> _History:
        return self._targets.setdefault(target, _History())

    def note_health(self, target: str, online: bool, fresh: bool) -> None:
        """The engine tells the governor each round whether the charger is online and its data fresh."""
        h = self._h(target)
        h.online, h.fresh = bool(online), bool(fresh)

    def reset(self, target: str) -> None:
        """A new plug-in starts clean (the user replugs to clear a fault)."""
        h = self._targets.get(target)
        if h is not None:
            h.sent.clear()

    def history(self, target: str) -> list[tuple[float, str, Any]]:
        return list(self._h(target).sent)

    # ------------------------------------------------------------------ rules
    def check(self, target: str, command: str, value: Any = None, *, user: bool = False) -> Decision:
        """May this command be sent now? Does not record it; call record() after sending."""
        now = self.clock()
        h = self._h(target)
        is_charger = target.startswith("charger:")
        if is_charger and not h.online:
            return Decision(False, "laderen er offline", "offline")
        if is_charger and not h.fresh:
            return Decision(False, "laderens data er ikke friske endnu", "stale")
        sent = list(h.sent)
        if command in TOGGLE_COMMANDS:
            toggles = [(t, c) for t, c, _ in sent if c in TOGGLE_COMMANDS]
            for window_s, limit in TOGGLE_WINDOWS:
                if sum(1 for t, _ in toggles if now - t < window_s) >= limit:
                    return Decision(False, f"højst {limit} start/stop pr. {window_s // 60} min", "window")
            if toggles and now - toggles[-1][0] < TOGGLE_MIN_SPACING_S:
                return Decision(False, f"mindst {TOGGLE_MIN_SPACING_S:.0f} s mellem start/stop", "spacing")
            if command in RESTART_COMMANDS:
                if any(c in RESTART_COMMANDS and now - t < RESTART_COOLDOWN_S for t, c in toggles):
                    return Decision(False, f"højst én genstart pr. {RESTART_COOLDOWN_S / 60:.0f} min", "restart")
                return Decision(True)
            same = START_COMMANDS if command in START_COMMANDS else STOP_COMMANDS
            opposite = STOP_COMMANDS if command in START_COMMANDS else START_COMMANDS
            for t, c in reversed(toggles):
                if c in same and now - t < SAME_TOGGLE_COOLDOWN_S:
                    return Decision(False, f"samme kommando for under {SAME_TOGGLE_COOLDOWN_S / 60:.0f} min siden", "repeat")
                if c in opposite and now - t < OPPOSITE_COOLDOWN_S:
                    return Decision(False, f"modsat kommando for under {OPPOSITE_COOLDOWN_S / 60:.0f} min siden", "opposite")
            return Decision(True)
        if command in CURRENT_COMMANDS:
            changes = [(t, c, v) for t, c, v in sent if c in CURRENT_COMMANDS]
            same_kind = [x for x in changes if x[1] == command]
            if same_kind and same_kind[-1][2] == value and now - same_kind[-1][0] < SAME_VALUE_COOLDOWN_S:
                return Decision(False, "samme værdi er lige sendt", "repeat")
            if changes and now - changes[-1][0] < CURRENT_MIN_SPACING_S:
                return Decision(False, f"mindst {CURRENT_MIN_SPACING_S:.0f} s mellem ændringer af strømmen", "spacing")
            return Decision(True)
        if command == "set_charge_limit":
            last = [x for x in sent if x[1] == command]
            if last and last[-1][2] == value and now - last[-1][0] < SAME_VALUE_COOLDOWN_S:
                return Decision(False, "samme ladegrænse er lige sendt", "repeat")
            return Decision(True)
        last = [x for x in sent if x[1] == command and x[2] == value]
        if last and now - last[-1][0] < OTHER_REPEAT_S:
            return Decision(False, "samme kommando er lige sendt", "repeat")
        return Decision(True)

    def record(self, target: str, command: str, value: Any = None) -> None:
        """Count a command that was sent (also one that failed at the other end: it may still have arrived)."""
        self._h(target).sent.append((self.clock(), command, value))
