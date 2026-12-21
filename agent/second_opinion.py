"""Blind second opinion: the last check before Trust mode applies a fix without a human.

Kumaran et al., "Competing Biases underlie Overconfidence and Underconfidence in LLMs", Nature Machine
Intelligence 8, 614-627 (2026), https://doi.org/10.1038/s42256-026-01217-9: a model that can see its own
earlier answer grows more confident in it and rarely changes its mind. Devon's confidence scores are
written in the same reply as the diagnosis they rate, so they may carry that bias.

So a fresh call gets the same evidence and is told nothing about the first diagnosis, fix or score.
Plain code compares the two answers. This can only stop an automatic fix, never allow one."""

from __future__ import annotations

import asyncio
import re

from agent.llm import prompts

TIMEOUT_S = 120  # including rate-limit waits; after that a human decides
SHA = re.compile(r"[0-9a-f]{7,40}")
FIELDS = ("root_cause", "suspect_commit", "fix_class", "stuck_pod")


def _clean(key: str, value):
    """Models sometimes write "null" as text. "none" is a real answer for fix_class only."""
    empty = ("", "null") if key == "fix_class" else ("", "null", "none", "n/a")
    return None if isinstance(value, str) and value.strip().lower() in empty else value


def _short(value) -> str:
    # A lone surrogate would crash the SQLite write; a bad answer must reach a human instead.
    return str(value)[:60].encode("utf-8", "replace").decode() if value else "none"


def disagreement(diagnosis: dict, opinion: dict, steps: list[dict] | None = None) -> str | None:
    """Why the two diagnoses differ, or None if they match. `steps` are the checked cluster actions
    of a fix without a PR; such a fix must be confirmed as one stuck pod and not a bad commit."""
    first, second = diagnosis.get("suspect_commit"), opinion.get("suspect_commit")
    if steps:
        if second:
            return f"a blind second opinion blames commit {_short(second)}, not a stuck pod"
        if opinion.get("fix_class") != "none":
            return f"a blind second opinion suggests a {_short(opinion.get('fix_class'))} fix, not a cluster action"
        if [s["name"] for s in steps] != [opinion.get("stuck_pod")]:
            return f"a blind second opinion names a different stuck pod ({_short(opinion.get('stuck_pod'))})"
        return None
    if not all(isinstance(c, str) and SHA.fullmatch(c) for c in (first, second)) \
            or not (first.startswith(second) or second.startswith(first)):
        return f"a blind second opinion blames a different commit ({_short(second)}, not {_short(first)})"
    if opinion.get("fix_class") != diagnosis.get("fix_class"):
        return (f"a blind second opinion suggests a different type of fix ({_short(opinion.get('fix_class'))}, "
                f"not {_short(diagnosis.get('fix_class'))})")
    return None


async def ask(llm, pack: str, diagnosis: dict, usage, steps: list[dict] | None = None,
              compare=disagreement) -> dict:
    """One model call that sees only the evidence pack. Any failure counts as "not confirmed"."""
    try:
        # MODEL_FAST: by default a different model, so also a separate per-minute budget on Groq.
        answer = await asyncio.wait_for(llm.json(prompts.SECOND_OPINION, pack, smart=False, usage=usage), TIMEOUT_S)
        opinion = {k: _clean(k, answer.get(k)) for k in FIELDS}
    except Exception as e:
        return {"result": "unavailable", "reason": f"the blind second opinion failed ({type(e).__name__})"}
    why = compare(diagnosis, opinion, steps)
    return {"result": "disagreed" if why else "agreed", "reason": why, **opinion}
