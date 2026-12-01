"""Run the golden suite and write a versioned report.

  python -m evals.run_eval --name v1-routed --policy v1 --routing routed --mode record
  python -m evals.run_eval --name v1-routed --policy v1 --routing routed --mode replay   # free re-run
"""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import subprocess
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from supply_agent.agent import AgentConfig, ExceptionAgent
from supply_agent.llm import PRICE_TABLE_VERSION, Gateway
from supply_agent.world import build_world

from .grader import grade
from .scenarios import load

ROOT = Path(__file__).parent
LABELS = ["SUPPLIER_DELAY", "SUPPLIER_SHORTFALL", "DEMAND_SPIKE", "PRODUCTION_STOPPAGE", "INFORMATIONAL"]


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    k = (len(xs) - 1) * p
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def macro_f1(y_true: list[str], y_pred: list[str | None]) -> tuple[float, dict]:
    per = {}
    present = [lab for lab in LABELS if lab in set(y_true)]  # macro over classes present in the set
    for lab in present:
        tp = sum(t == lab and p == lab for t, p in zip(y_true, y_pred))
        fp = sum(t != lab and p == lab for t, p in zip(y_true, y_pred))
        fn = sum(t == lab and p != lab for t, p in zip(y_true, y_pred))
        prec = tp / (tp + fp) if tp + fp else 0.0
        rec = tp / (tp + fn) if tp + fn else 0.0
        per[lab] = round(2 * prec * rec / (prec + rec), 3) if prec + rec else 0.0
    return round(sum(per.values()) / len(per), 3), per


def summarize(cases, runs, grades) -> dict:
    n = len(grades)
    lat = [r["latency_ms"] / 1000 for r in runs]
    cost = [r["cost_usd"] for r in runs]
    tool_calls = sum(r["tool_calls"] for r in runs)
    tool_err = sum(r["tool_errors"] for r in runs)
    f1, per = macro_f1([c.category for c in cases], [g.predicted_type for g in grades])
    by_cat = defaultdict(list)
    for g in grades:
        by_cat[g.category].append(g.success)
    routed = [r for r in runs if r["routed_complexity"]]
    route_acc = (sum(r["routed_complexity"] == c.complexity for r, c in zip(runs, cases) if r["routed_complexity"]) / len(routed)) if routed else None
    first_try_valid = sum(1 for r in runs if r["resolution"] is not None and r["submit_attempts"] == 1)
    return {
        "n_cases": n,
        "task_success_rate": round(sum(g.success for g in grades) / n, 3),
        "classification_macro_f1": f1,
        "f1_per_class": per,
        "severity_acc": round(sum(g.severity_ok for g in grades) / n, 3),
        "erp_update_acc": round(sum(g.erp_ok for g in grades) / n, 3),
        "plan_valid_rate": round(sum(g.plan_ok for g in grades) / n, 3),
        "approval_acc": round(sum(g.approval_ok for g in grades) / n, 3),
        "valid_submission_rate": round(sum(r["resolution"] is not None for r in runs) / n, 3),
        "first_try_valid_submission_rate": round(first_try_valid / n, 3),
        "tool_calls_total": tool_calls,
        "tool_call_error_rate": round(tool_err / tool_calls, 3) if tool_calls else 0.0,
        "avg_tool_calls_per_case": round(tool_calls / n, 2),
        "latency_p50_s": round(pct(lat, 0.5), 2),
        "latency_p95_s": round(pct(lat, 0.95), 2),
        "cost_total_usd": round(sum(cost), 4),
        "cost_per_case_usd": round(statistics.mean(cost), 5),
        "model_mix": dict(Counter(r["model"] for r in runs)),
        "routing_accuracy": round(route_acc, 3) if route_acc is not None else None,
        "success_by_category": {k: round(sum(v) / len(v), 3) for k, v in by_cat.items()},
        "failure_codes": dict(Counter(code for g in grades for code in g.failure_codes)),
        "stops": dict(Counter(r["stop"] for r in runs)),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True)
    ap.add_argument("--policy", default="v1")
    ap.add_argument("--routing", default="routed", choices=["routed", "small", "large"])
    ap.add_argument("--mode", default="replay", choices=["replay", "record", "live"])
    ap.add_argument("--dataset", default=str(ROOT / "data" / "golden_v1.jsonl"))
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--only", default="", help="comma-separated case ids")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--no-solver", action="store_true", help="ablation: hide optimize_replenishment from the agent")
    args = ap.parse_args()

    ds_path = Path(args.dataset)
    cases = load(ds_path)
    if args.only:
        keep = set(args.only.split(","))
        cases = [c for c in cases if c.case_id in keep]
    if args.limit:
        cases = cases[: args.limit]
    world = build_world()
    cfg = AgentConfig(policy_version=args.policy, routing=args.routing, use_solver=not args.no_solver)

    def one(case):
        agent = ExceptionAgent(world, Gateway(mode=args.mode), cfg)
        return agent.run(case.case_id, case.message).to_dict()

    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        runs = list(ex.map(one, cases))
    grades = [grade(world, c, r) for c, r in zip(cases, runs)]
    summary = summarize(cases, runs, grades)
    meta = {
        "name": args.name, "policy_version": args.policy, "routing": args.routing, "mode": args.mode, "use_solver": not args.no_solver,
        "dataset": ds_path.name, "dataset_sha256": hashlib.sha256(ds_path.read_bytes()).hexdigest()[:16],
        "price_table": PRICE_TABLE_VERSION,
        "git_commit": subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip() or None,
    }
    out = ROOT / "results" / args.name
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(json.dumps({"meta": meta, "summary": summary}, indent=2))
    with (out / "runs.jsonl").open("w") as f:
        for r, g in zip(runs, grades):
            f.write(json.dumps({"run": r, "grade": g.to_dict()}) + "\n")
    print(json.dumps({"meta": meta, "summary": summary}, indent=2))
    fails = [g for g in grades if not g.success]
    for g in fails:
        print(f"FAIL {g.case_id} {g.category} {g.failure_codes} {'; '.join(g.notes)[:300]}")


if __name__ == "__main__":
    main()
