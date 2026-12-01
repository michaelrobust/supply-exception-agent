"""The grader must give 100% to the reference answers and catch planted defects."""
from pathlib import Path

from evals.grader import grade
from evals.scenarios import load
from supply_agent.world import build_world

CASES = load(Path(__file__).parent.parent / "evals" / "data" / "golden_v1.jsonl")
WORLD = build_world()


def oracle(case):
    e = case.expected
    acts = [{"kind": a["kind"], "sku": a["sku"], "source": a["source"], "destination": a["destination"], "qty": a["qty"]}
            for a in (e.plan or {}).get("actions", [])]
    return {"resolution": {"exception_type": e.exception_type, "severity": e.severity, "sku": e.sku, "warehouse": e.warehouse,
                           "erp_updates": e.erp_updates, "actions": acts, "requires_approval": e.requires_approval}}


def test_oracle_scores_100():
    bad = [(c.case_id, g.notes) for c in CASES if not (g := grade(WORLD, c, oracle(c))).success]
    assert not bad, bad


def test_planted_defects_are_caught():
    caught = 0
    planted = 0
    for c in CASES:
        r = oracle(c)
        acts = r["resolution"]["actions"]
        if not acts:
            continue
        planted += 1
        big = max(acts, key=lambda a: a["qty"])
        big["qty"] = big["qty"] * 3  # over-transfer / over-order on the main line
        if not grade(WORLD, c, r).plan_ok:
            caught += 1
    assert planted and caught == planted, (caught, planted)
