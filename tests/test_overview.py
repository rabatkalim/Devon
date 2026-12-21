"""The manager's overview: outcomes add up, and times are measured from real state changes."""

import time

from agent.store import Store
from tests.test_server import client


def incident(store, path, ago, approver=None, **fields):
    """An incident that started `ago` seconds back; `path` is [(state, seconds after the start)]."""
    iid = store.create("demo/api", "demo", "api", "critical", "t")
    t0 = time.time() - ago
    store._x("UPDATE transitions SET ts=? WHERE incident_id=?", (t0, iid))
    for state, after in path:
        store.transition(iid, state)
        store._x("UPDATE transitions SET ts=? WHERE incident_id=? AND to_state=?", (t0 + after, iid, state))
    closed = {"resolved": t0 + path[-1][1]} if path and path[-1][0] in ("RESOLVED", "ESCALATED") else {}
    store.update(iid, created=t0, approver=approver, **closed, **fields)
    return iid


def get(store, hours=24):
    return client(store).get(f"/api/overview?hours={hours}").json()


def test_outcomes_add_up_and_noise_is_left_out():
    s = Store(":memory:")
    incident(s, [("AWAITING_APPROVAL", 60), ("APPLYING", 90), ("RESOLVED", 200)], 1000, "Maor", diagnosis={"fix_class": "resources"})
    incident(s, [("APPLYING", 50), ("RESOLVED", 100)], 900, "devon (trust)", diagnosis={"fix_class": "resources"})
    incident(s, [("ESCALATED", 40)], 800, diagnosis={"fix_class": "none"})
    incident(s, [("INVESTIGATING", 4)], 30)
    incident(s, [("DROPPED", 5)], 700)

    o = get(s)

    assert (o["total"], o["fixed"], o["handed"], o["open"], o["auto"]) == (4, 2, 1, 1, 1)
    assert len(o["items"]) == 4
    assert round(o["median_fix_s"]) == 150 and round(o["median_wait_s"]) == 30   # auto-applied fixes don't count as waiting
    assert o["causes"][0] == {"cause": "resources", "count": 2}
    assert {c["cause"] for c in o["causes"]} == {"resources", "none", "undiagnosed"}


def test_only_the_period_counts_and_cleared_incidents_stay_in():
    s = Store(":memory:")
    incident(s, [("RESOLVED", 60)], 2 * 3600)
    recent = incident(s, [("RESOLVED", 60)], 600)
    s.clear_finished(recent)

    assert get(s, 1)["total"] == 1 and get(s, 24)["total"] == 2


def test_cluster_action_is_its_own_cause_and_empty_period_is_fine():
    s = Store(":memory:")
    assert get(s)["total"] == 0 and get(s)["median_fix_s"] is None
    incident(s, [("RESOLVED", 60)], 600, diagnosis={"fix_class": "none"}, actions={"steps": [{"kind": "Pod", "name": "a"}]})
    assert get(s)["causes"] == [{"cause": "action", "count": 1}]


def test_period_is_bounded():
    assert client(Store(":memory:")).get("/api/overview?hours=99999").status_code == 422


def test_compares_with_the_period_before_and_counts_noise_apart():
    s = Store(":memory:")
    incident(s, [("RESOLVED", 100)], 90 * 60, tokens=1000)
    incident(s, [("RESOLVED", 60)], 600, tokens=4000)
    incident(s, [("DROPPED", 5)], 500, tokens=500)

    o = get(s, 1)

    assert (o["total"], o["noise"], o["tokens"]) == (1, 1, 4500)
    assert o["previous"]["total"] == 1 and round(o["previous"]["median_fix_s"]) == 100 and o["previous"]["tokens"] == 1000


def test_attention_lists_approvals_first_and_drops_problems_solved_since():
    s = Store(":memory:")
    old_open = incident(s, [("INVESTIGATING", 4)], 5 * 3600)                    # open, though it started before the period
    incident(s, [("ESCALATED", 40)], 1800)                                      # same service broke again later and was fixed
    waiting = incident(s, [("AWAITING_APPROVAL", 60)], 1200)
    incident(s, [("RESOLVED", 60)], 600)
    assert [i["id"] for i in get(s, 1)["attention"]] == [waiting, old_open]

    handed = incident(s, [("ESCALATED", 40)], 300)
    assert [i["id"] for i in get(s, 1)["attention"]] == [waiting, old_open, handed]


def test_reading_from_several_threads_at_once_is_safe():
    """The overview, metrics and fleet pages read in worker threads while the board reads in the main one."""
    from concurrent.futures import ThreadPoolExecutor
    s = Store(":memory:")
    ids = [s.create(f"demo/w{n}", "demo", f"w{n}", "critical", "down") for n in range(20)]

    def read(n):
        iid = ids[n % len(ids)]
        return s.get(iid)["id"] == iid and [t["incident_id"] for t in s.transitions(iid)] == [iid]
    with ThreadPoolExecutor(8) as pool:
        assert all(pool.map(read, range(4000)))
