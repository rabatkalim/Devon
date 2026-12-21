"""Eval harness scoring (A2-4). The runner itself needs a cluster; these cover how runs are judged."""

from chaos.cli import FAULTS
from tests.eval.harness import Run, markdown, pick_incident, score, summarize

SHA = "3f9c2ab71d0e4c55aa"


def inc(**kw):
    base = {"id": 5, "workload": "api", "namespace": "demo", "state": "RESOLVED", "created": 1030.0, "resolved": 1200.0,
            "fix_class": "resources", "suspect_commit": "3f9c2ab", "tokens": 4200, "llm_calls": 1,
            "approver": "eval", "transitions": [{"note": "healthy"}]}
    return {**base, **kw}


def test_resolved_fault_with_right_class_and_commit_scores_fully():
    r = score("oom-limit", 1, FAULTS["oom-limit"], inc(), SHA, 1000.0)
    assert r.class_ok and r.commit_ok and r.diagnosis_ok and r.outcome_ok
    assert r.time_to_detect_s == 30.0 and r.time_to_fix_s == 200.0 and r.tokens == 4200


def test_wrong_commit_is_a_wrong_diagnosis_even_if_fixed():
    r = score("oom-limit", 1, FAULTS["oom-limit"], inc(suspect_commit="deadbee"), SHA, 1000.0)
    assert r.class_ok and not r.commit_ok and not r.diagnosis_ok and r.outcome_ok


def test_too_short_or_missing_commit_does_not_count():
    assert not score("oom-limit", 1, FAULTS["oom-limit"], inc(suspect_commit="3f"), SHA, 0).commit_ok
    assert not score("oom-limit", 1, FAULTS["oom-limit"], inc(suspect_commit=None), SHA, 0).commit_ok


def test_app_bug_is_correct_only_when_escalated():
    good = score("app-bug", 1, FAULTS["app-bug"], inc(state="ESCALATED", fix_class="none", resolved=None), SHA, 1000.0)
    assert good.outcome_ok and good.class_ok and good.time_to_fix_s is None
    bad = score("app-bug", 1, FAULTS["app-bug"], inc(fix_class="image"), SHA, 1000.0)
    assert not bad.outcome_ok and not bad.class_ok


def test_no_incident_and_timeout_are_failures():
    r = score("bad-image", 1, FAULTS["bad-image"], None, SHA, 0)
    assert r.state == "NO_INCIDENT" and not (r.diagnosis_ok or r.outcome_ok)
    r = score("bad-image", 1, FAULTS["bad-image"], inc(state="VERIFYING", fix_class="image"), SHA, 0, state_override="TIMEOUT")
    assert r.state == "TIMEOUT" and r.class_ok and not r.outcome_ok


def test_pick_incident_ignores_older_dropped_and_downstream_ones():
    items = [
        {"id": 3, "workload": "api", "namespace": "demo", "state": "RESOLVED"},     # previous run
        {"id": 4, "workload": "frontend", "namespace": "demo", "state": "DROPPED"},  # downstream symptom
        {"id": 6, "workload": "api", "namespace": "demo", "state": "DROPPED"},      # recovered blip
        {"id": 7, "workload": "api", "namespace": "shop", "state": "INVESTIGATING"},  # same name, other namespace
        {"id": 8, "workload": "api", "namespace": "demo", "state": "INVESTIGATING"},
        {"id": 9, "workload": "api", "namespace": "demo", "state": "DETECTED"},
    ]
    assert pick_incident(items, "api", "demo", after_id=3)["id"] == 8


def test_summary_and_table():
    runs = [score("oom-limit", n, FAULTS["oom-limit"], inc(suspect_commit=c), SHA, 1000.0)
            for n, c in ((1, "3f9c2ab"), (2, "deadbee"))]
    runs.append(score("app-bug", 1, FAULTS["app-bug"], inc(state="ESCALATED", fix_class="none"), SHA, 1000.0))
    rows = summarize(runs)
    oom = rows[0]
    assert oom["runs"] == 2 and oom["diagnosis"] == 0.5 and oom["outcome"] == 1.0 and oom["fix_s"] == 200.0
    md = markdown(rows, approve=True)
    assert "| oom-limit (resources) | 2 | 50% | 100% | 100% | 30s | 200s | 4200 |" in md
    assert "| **All** | 3 | **67%**" in md
    assert all(isinstance(r, Run) for r in runs)


def test_wedge_is_right_when_no_commit_is_blamed_and_a_pod_is_deleted():
    f = FAULTS["wedge"]
    action = {"steps": [{"type": "delete_pod", "kind": "Pod", "name": "api-1"}], "results": []}
    good = score("wedge", 1, f, inc(fix_class="none", suspect_commit=None, actions=action), "", 1000.0)
    assert good.class_ok and good.commit_ok and good.diagnosis_ok and good.outcome_ok
    blamed = score("wedge", 1, f, inc(fix_class="none", suspect_commit="3f9c2ab", actions=action), "", 1000.0)
    assert blamed.class_ok and not blamed.commit_ok and not blamed.diagnosis_ok
    yaml_fix = score("wedge", 1, f, inc(fix_class="probe", suspect_commit=None, actions=None), "", 1000.0)
    assert not yaml_fix.class_ok and yaml_fix.outcome_ok  # resolved, but by the wrong kind of fix
    escalated = score("wedge", 1, f, inc(state="ESCALATED", fix_class="none", suspect_commit=None, actions=action), "", 0)
    assert not escalated.outcome_ok
