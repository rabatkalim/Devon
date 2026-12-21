"""Trust mode: may this fix be applied without a human? Plain code, no model call.

Trust is earned per fix. Anything that doesn't clearly qualify goes to a human, with the reason."""

from __future__ import annotations

from agent.config import Settings

AUTO_APPROVER = "devon (trust)"
NO_CHANGE = "no live objects change"  # what gate.validate.blast_radius reports for a no-op fix


def approval_reason(s: Settings, live_mode: str, inc: dict, diagnosis: dict, fix: dict, gate: dict,
                    auto_last_hour: int) -> str | None:
    """Why this fix needs a human, or None if Devon may apply it. For incidents opened in trust mode."""
    if live_mode != "trust":
        return "Trust mode was switched off"
    if inc.get("reject_reason"):
        return "a human rejected an earlier fix for this incident"
    if not gate.get("passed"):
        return "the validation gate did not pass"
    # With SIMULATE on, the sandbox must have proved both the diagnosis and the fix. A fix it could not
    # simulate (PVC faults, sandbox unavailable) goes to a human. With SIMULATE off, nothing changes.
    sim = next((c for c in gate.get("checks", []) if c.get("name") == "simulation"), None)
    if sim and not (sim.get("skipped") and sim.get("reason") == "disabled"):
        if sim.get("skipped"):
            return f"the fix could not be simulated ({sim.get('detail') or sim.get('reason')})"
        if not (sim.get("ok") and sim.get("reproduced") and sim.get("fixed")):
            return "the simulation did not prove the fix"
    blast = gate.get("blast_radius") or []
    if not blast:
        return "the blast radius is unknown"
    if blast == [NO_CHANGE]:
        return "the fix changes no live object, so it cannot be what resolves the problem"
    if any(b.startswith("delete ") for b in blast):
        return "the fix deletes cluster objects"
    if fix.get("risk") != "low":
        return f"risk is {fix.get('risk') or 'unknown'}, not low"
    return _confidence_and_limit(s, diagnosis, auto_last_hour)


def action_approval_reason(s: Settings, live_mode: str, inc: dict, diagnosis: dict, auto_last_hour: int) -> str | None:
    """The same question for a fix made only of cluster actions (no PR, so no gate and no risk
    rating). The steps have already passed agent/actions.py, which is what bounds the damage.
    Automatic actions count toward the same hourly limit as automatic merges."""
    if live_mode != "trust":
        return "Trust mode was switched off"
    if inc.get("reject_reason"):
        return "a human rejected an earlier fix for this incident"
    return _confidence_and_limit(s, diagnosis, auto_last_hour)


def _confidence_and_limit(s: Settings, diagnosis: dict, auto_last_hour: int) -> str | None:
    confidence = float(diagnosis.get("confidence") or 0)
    if not confidence >= s.trust_min_confidence:  # written this way so NaN also needs a human
        return f"confidence {confidence:g} is below {s.trust_min_confidence:g}"
    if auto_last_hour >= s.trust_max_auto_per_hour:
        return f"the limit of {s.trust_max_auto_per_hour} automatic fixes per hour is reached"
    return None
