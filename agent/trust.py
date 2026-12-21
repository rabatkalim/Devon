"""Trust mode: may this fix be applied without a human? Plain code, no model call.

Trust is earned per fix. Anything that doesn't clearly qualify goes to a human, with the reason."""

from __future__ import annotations

from agent.config import Settings

AUTO_APPROVER = "devon (trust)"


def approval_reason(s: Settings, live_mode: str, inc: dict, diagnosis: dict, fix: dict, gate: dict,
                    auto_last_hour: int) -> str | None:
    """Why this fix needs a human, or None if Devon may apply it. For incidents opened in trust mode."""
    if live_mode != "trust":
        return "Trust mode was switched off"
    if inc.get("reject_reason"):
        return "a human rejected an earlier fix for this incident"
    if not gate.get("passed"):
        return "the validation gate did not pass"
    # The simulation check doesn't exist yet. Once the gate reports one, it must have proved the fix.
    sim = next((c for c in gate.get("checks", []) if c.get("name") == "simulation"), None)
    if sim and not (sim.get("ok") and sim.get("reproduced") and sim.get("fixed")):
        return "the simulation did not prove the fix"
    blast = gate.get("blast_radius") or []
    if not blast:
        return "the blast radius is unknown"
    if any(b.startswith("delete ") for b in blast):
        return "the fix deletes cluster objects"
    if fix.get("risk") != "low":
        return f"risk is {fix.get('risk') or 'unknown'}, not low"
    confidence = float(diagnosis.get("confidence") or 0)
    if not confidence >= s.trust_min_confidence:  # written this way so NaN also needs a human
        return f"confidence {confidence:g} is below {s.trust_min_confidence:g}"
    if auto_last_hour >= s.trust_max_auto_per_hour:
        return f"the limit of {s.trust_max_auto_per_hour} automatic fixes per hour is reached"
    return None
