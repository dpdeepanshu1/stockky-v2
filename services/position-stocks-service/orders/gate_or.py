"""orders/gate_or.py - round 709 (E731): an OR group over the market-read gates of a Position Stocks LONG entry. Pure; no DB; never raises.

Found (30 Nov, 5 sessions): time_machine, order_flow and structure each refused alone, so ONE "no" out of three independent reads ended an entry and the book took no
long trade. With ENTRY_GATE_OR_MODE=live the three are an OR group: the entry is blocked only when fewer than ENTRY_GATE_OR_MIN_PASS of them pass (default 1 = all three
must refuse). A gate that is off, slow or has no opinion counts as a pass. An out-voted refusal adds ENTRY_GATE_OR_PEN_POINTS per refused gate to the soft-penalty points
(key "or_gate"), so the size shrinks (base / (1 + points)) and the existing total-skip limit still applies.

entry.py calls defers(gate) at each of the three gates (True = keep the refusal here instead of ending the entry), then evaluate(refused) once after the last one.
The blocking reason STARTS with the first refusal's own text, so the skip-reason families and the symbol-specific prefix list keep working.
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional, Tuple

import config

logger = logging.getLogger("position-stocks-gate-or")

GATES_ORDER = ("time_machine", "order_flow", "structure")      # the order the gates run in orders/entry.py

_stats = {"checked": 0, "all_passed": 0, "outvoted": 0, "blocked": 0}


def mode() -> str:
    m = str(getattr(config, "ENTRY_GATE_OR_MODE", "live") or "live").strip().lower()
    return m if m in ("live", "off") else "live"


def group() -> Tuple[str, ...]:
    try:
        raw = {x.strip().lower() for x in str(getattr(config, "ENTRY_GATE_OR_GROUP", "") or "").split(",") if x.strip()}
        return tuple(g for g in GATES_ORDER if g in raw)
    except Exception:  # noqa: BLE001
        return GATES_ORDER


def min_pass(n_group: Optional[int] = None) -> int:
    try:
        n = len(group()) if n_group is None else int(n_group)
        return max(1, min(int(getattr(config, "ENTRY_GATE_OR_MIN_PASS", 1) or 1), max(1, n)))
    except (TypeError, ValueError):
        return 1


def active() -> bool:
    return mode() == "live" and len(group()) >= 2


def defers(gate: str) -> bool:
    return active() and gate in group()


def points(n_refused: int) -> float:
    try:
        per = float(getattr(config, "ENTRY_GATE_OR_PEN_POINTS", 0.5))
        per = per if per == per and 0.0 <= per <= 3.0 else 0.5
        return round(per * max(0, int(n_refused)), 4)
    except (TypeError, ValueError):
        return 0.0


def evaluate(refused: Dict[str, str]) -> Tuple[bool, List[str], float, str]:
    """(blocked, refused gate names in running order, penalty points, reason). Never raises (a failure = not blocked, no points)."""
    try:
        grp = group()
        hit = [g for g in grp if refused.get(g)]
        _stats["checked"] += 1
        if not hit:
            _stats["all_passed"] += 1
            return False, [], 0.0, ""
        passes = len(grp) - len(hit)
        need = min_pass(len(grp))
        if passes < need:
            _stats["blocked"] += 1
            first = str(refused[hit[0]])
            rest = " | ".join(f"{g}: {str(refused[g])[:120]}" for g in hit[1:])
            reason = f"{first} || OR_GATE_GROUP: {len(hit)} of {len(grp)} market-read gates refused, {passes} passed, {need} needed to pass" + (f" ({rest})" if rest else "")
            return True, hit, 0.0, reason
        _stats["outvoted"] += 1
        return False, hit, points(len(hit)), ""
    except Exception as e:  # noqa: BLE001
        logger.debug("gate_or evaluate failed (not blocking): %s", e)
        return False, [], 0.0, ""


def stats() -> dict:
    return dict(_stats, mode=mode(), group=list(group()), min_pass=min_pass(), pen_points=float(getattr(config, "ENTRY_GATE_OR_PEN_POINTS", 0.5)))
