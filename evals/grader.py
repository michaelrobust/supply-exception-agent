"""Deterministic grader. No LLM-as-judge: every check is computed from the world.

Plan validity is checked by an independent validator (not by re-running the
agent's own tool), so an agent that copies a bad tool output still fails.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict

from supply_agent.world import World

from .scenarios import Case

COVERAGE_TOL = 0.02
COST_TOL = 0.10


@dataclass
class Grade:
    case_id: str
    category: str
    complexity: str
    predicted_type: str | None
    type_ok: bool
    severity_ok: bool
    target_ok: bool
    erp_ok: bool
    plan_ok: bool
    approval_ok: bool
    success: bool
    failure_codes: list[str]
    notes: list[str]

    def to_dict(self):
        return asdict(self)


def _norm_update(u: dict) -> tuple:
    field = u["field"].lower().strip()
    field = {"eta": "eta_day", "eta_date": "eta_day", "quantity": "qty", "confirmed_qty": "qty"}.get(field, field)
    val = str(u["new_value"]).lower().strip()
    if field == "status":
        val = "cancelled" if val.startswith("cancel") else val
    return (u["po_id"], field, val)


def validate_plan(world: World, case: Case, actions: list[dict], notes: list[str]) -> bool:
    exp = case.expected
    if exp.plan is None:  # nothing should be ordered or moved
        if actions:
            notes.append("actions proposed although there is no breach")
        return not actions
    need_by, sku, wh = exp.need_by_day, exp.sku, exp.warehouse
    allowed_skus = {sku} | (set(world.skus[sku].substitutes) if exp.allow_substitutes else set())
    unavailable = {tuple(u) for u in exp.unavailable}
    covered, cost = 0, 0.0
    used_from: dict[tuple[str, str], int] = {}
    for a in actions:
        if a["destination"] != wh:
            notes.append(f"action ships to {a['destination']} not {wh}")
            return False
        if a["sku"] not in allowed_skus:
            notes.append(f"sku {a['sku']} not allowed here")
            return False
        q = a["qty"]
        if a["kind"] == "TRANSFER":
            src = a["source"]
            if src not in world.warehouses:
                notes.append(f"unknown source {src}")
                return False
            if src == wh and a["sku"] == sku:
                notes.append("transfer to itself")
                return False
            lead = 0 if src == wh else world.lanes[(src, wh)].lead_time_days
            used_from[(a["sku"], src)] = used_from.get((a["sku"], src), 0) + q
            if used_from[(a["sku"], src)] > world.transferable(a["sku"], src, need_by):
                notes.append(f"transfer from {src} exceeds spare stock (would breach source safety stock)")
                return False
            cost += q * (0 if src == wh else world.lanes[(src, wh)].cost_per_unit)
        else:
            sup = world.suppliers.get(a["source"])
            if sup is None or not sup.approved or a["sku"] not in sup.skus:
                notes.append(f"supplier {a['source']} not approved/able for {a['sku']}")
                return False
            if (sup.id, a["sku"]) in unavailable:
                notes.append(f"{sup.id} cannot ship {a['sku']} (stoppage)")
                return False
            if not (sup.moq <= q <= sup.max_order_qty):
                notes.append(f"PO qty {q} violates MOQ/max ({sup.moq}-{sup.max_order_qty})")
                return False
            lead = sup.expedite_lead_time_days if a["kind"] == "EXPEDITE_PO" else sup.lead_time_days
            unit = world.skus[a["sku"]].unit_cost + (sup.expedite_premium if a["kind"] == "EXPEDITE_PO" else 0)
            cost += q * unit + 250
        if lead > need_by:
            notes.append(f"{a['kind']} from {a['source']} arrives day {lead}, after need-by day {need_by}")
            return False
        covered += q
    ref = exp.plan
    target = min(exp.shortage_units, ref["covered_units"])
    if covered < target * (1 - COVERAGE_TOL):
        notes.append(f"covers {covered} units; reference covers {target}")
        return False
    if covered > max(ref["covered_units"], exp.shortage_units) * (1 + COST_TOL) + 1:
        notes.append(f"over-covers: {covered} units vs needed {exp.shortage_units}")
        return False
    if cost > ref["total_cost"] * (1 + COST_TOL) + 1:
        notes.append(f"plan cost ${cost:,.0f} vs optimal ${ref['total_cost']:,.0f}")
        return False
    return True


def grade(world: World, case: Case, run: dict) -> Grade:
    exp = case.expected
    res = run.get("resolution")
    notes: list[str] = []
    codes: list[str] = []
    if res is None:
        codes.append("F002_NO_VALID_SUBMISSION")
        return Grade(case.case_id, case.category, case.complexity, None, False, False, False, False, False, False, False, codes, [run.get("stop", ""), run.get("error") or ""])

    type_ok = res["exception_type"] == exp.exception_type
    sev_ok = res["severity"] == exp.severity
    if exp.exception_type == "INFORMATIONAL":
        target_ok = True
    else:
        target_ok = res.get("sku") == exp.sku and res.get("warehouse") == exp.warehouse
    erp_ok = {_norm_update(u) for u in res.get("erp_updates", [])} == {_norm_update(u) for u in exp.erp_updates}
    plan_ok = validate_plan(world, case, res.get("actions", []), notes)
    appr_ok = bool(res.get("requires_approval")) == exp.requires_approval

    if not type_ok:
        codes.append("F001_WRONG_CLASSIFICATION")
    if not sev_ok:
        codes.append("F006_WRONG_SEVERITY")
    if not target_ok:
        codes.append("F008_WRONG_TARGET")
    if not erp_ok:
        codes.append("F009_WRONG_ERP_UPDATE")
        notes.append(f"erp got {res.get('erp_updates')} expected {exp.erp_updates}")
    if not plan_ok:
        codes.append("F007_INVALID_OR_SUBOPTIMAL_PLAN")
    if not appr_ok:
        codes.append("F014_WRONG_APPROVAL_FLAG")
    success = type_ok and sev_ok and target_ok and erp_ok and plan_ok and appr_ok
    return Grade(case.case_id, case.category, case.complexity, res["exception_type"], type_ok, sev_ok, target_ok, erp_ok, plan_ok, appr_ok, success, codes, notes)
