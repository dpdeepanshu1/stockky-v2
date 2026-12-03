"""entry_engine/gate_or.py - round 709 (E731): an OR group over the market-read gates of a Real Trade long entry. Pure; no DB; never raises.

Found (30 Nov, 5 sessions, 842 blocked name-days): order_flow, structure and time_machine each refused alone, so ONE "no" out of three independent reads stopped an
entry and the book took no trades. With ENTRY_GATE_OR_MODE=live the three are an OR group: the entry is blocked only when fewer than ENTRY_GATE_OR_MIN_PASS of them
pass (default 1 = all three must refuse). A gate that is off, slow or has no opinion counts as a pass. A refusal that was out-voted is not thrown away: it shrinks the
size by ENTRY_GATE_OR_PEN_PER_REFUSAL per refused gate (one soft size penalty, key "or_gate", inside the existing stack and its floor).

entry.py calls defers(gate) at each of the three gates (True = record the refusal here instead of a WAIT), then evaluate(refused) once after the last of them.
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional, Tuple

import config

logger = logging.getLogger("real-trade-gate-or")

GATES_ORDER = ("order_flow", "structure", "time_machine")      # the order the gates run in entry.py; also the tag reported when the group blocks

_stats = {"checked": 0, "all_passed": 0, "outvoted": 0, "blocked": 0}


def mode() -> str:
    """Round 714 (E736): RT_ENTRY_GATE_OR_MODE (live | off) wins for Real Trade when set; empty = follow ENTRY_GATE_OR_MODE (shared with Position Stocks)."""
    own = str(getattr(config, "RT_ENTRY_GATE_OR_MODE", "") or "").strip().lower()
    if own in ("live", "off"):
        return own
    m = str(getattr(config, "ENTRY_GATE_OR_MODE", "live") or "live").strip().lower()
    return m if m in ("live", "off") else "live"


def group() -> Tuple[str, ...]:
    """The gates in the OR group, in running order. Unknown names are ignored."""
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
    """True when the OR group changes anything: live, and at least two gates in the group (one gate alone is the old behaviour)."""
    return mode() == "live" and len(group()) >= 2


def defers(gate: str) -> bool:
    """True when a refusal by `gate` is recorded and judged with the others, instead of ending the entry on the spot."""
    return active() and gate in group()


def penalty(n_refused: int) -> float:
    try:
        per = float(getattr(config, "ENTRY_GATE_OR_PEN_PER_REFUSAL", 0.80))
        per = per if per == per and 0.3 <= per <= 1.0 else 0.80
        return max(0.3, per ** max(0, int(n_refused)))
    except (TypeError, ValueError):
        return 1.0


def evaluate(refused: Dict[str, str]) -> Tuple[bool, List[str], Optional[float], str]:
    """(blocked, refused gate names in running order, size multiplier or None, reason).

    `refused` maps gate name -> its refusal reason, only for gates that refused. A gate of the group that is missing from it passed (or had no opinion).
    blocked = the passes fewer than min_pass. Never raises (a failure returns not blocked, no penalty).
    """
    try:
        grp = group()
        hit = [g for g in grp if refused.get(g)]
        if not hit:
            _stats["checked"] += 1
            _stats["all_passed"] += 1
            return False, [], None, ""
        passes = len(grp) - len(hit)
        need = min_pass(len(grp))
        _stats["checked"] += 1
        if passes < need:
            _stats["blocked"] += 1
            reason = (f"OR gate group: {len(hit)} of {len(grp)} market-read gates refused, {passes} passed, {need} needed to pass. "
                      + " | ".join(f"{g}: {refused[g]}" for g in hit))
            return True, hit, None, reason
        _stats["outvoted"] += 1
        return False, hit, penalty(len(hit)), ""
    except Exception as e:  # noqa: BLE001
        logger.debug("gate_or evaluate failed (not blocking): %s", e)
        return False, [], None, ""


def stats() -> dict:
    return dict(_stats, mode=mode(), group=list(group()), min_pass=min_pass(), pen_per_refusal=float(getattr(config, "ENTRY_GATE_OR_PEN_PER_REFUSAL", 0.80)))
