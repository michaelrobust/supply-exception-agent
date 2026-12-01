"""Replenishment MILP (OR-Tools CP-SAT).

The LLM never computes quantities itself: it frames the problem (which SKU, which
warehouse, how many units, by when, are substitutes allowed) and this solver
returns the cost-optimal mix of transfers and new purchase orders.

minimize   sum(transfer qty * lane cost)
         + sum(PO qty * (unit cost [+ expedite premium]) + fixed order cost * opened)
         + substitution penalty * substitute units
         + stockout penalty * uncovered units
subject to on-time supply + uncovered >= shortage
           transfer qty <= units the source can spare above its own safety stock
           MOQ <= PO qty <= max order qty   (only if the PO is opened)
           only approved suppliers, only options that arrive by need_by_day
"""

from __future__ import annotations

from dataclasses import dataclass, asdict

from ortools.sat.python import cp_model

from .world import World

FIXED_ORDER_COST = 250.0
SUBSTITUTION_PENALTY = 0.50  # $/unit, prefer the original SKU when it is available
STOCKOUT_PENALTY_MULT = 5.0  # x unit cost per uncovered unit
SCALE = 100  # CP-SAT needs integer costs: work in cents


@dataclass
class Option:
    kind: str  # TRANSFER | EXPEDITE_PO | NEW_PO
    sku: str
    source: str  # warehouse id or supplier id
    lead_time_days: int
    unit_cost: float
    fixed_cost: float
    min_qty: int
    max_qty: int
    substitute: bool


@dataclass
class PlannedAction:
    kind: str
    sku: str
    source: str
    destination: str
    qty: int
    arrival_day: int
    cost: float
    substitute: bool


@dataclass
class Plan:
    status: str  # OPTIMAL | PARTIAL | NO_SHORTAGE | INFEASIBLE
    actions: list[PlannedAction]
    covered_units: int
    uncovered_units: int
    total_cost: float
    considered_options: int

    def to_dict(self) -> dict:
        d = asdict(self)
        d["total_cost"] = round(self.total_cost, 2)
        for a in d["actions"]:
            a["cost"] = round(a["cost"], 2)
        return d


def candidate_options(world: World, sku: str, wh: str, need_by_day: int, allow_substitutes: bool) -> list[Option]:
    skus = [sku] + (list(world.skus[sku].substitutes) if allow_substitutes else [])
    opts: list[Option] = []
    for s in skus:
        is_sub = s != sku
        if s in world.quality_holds:
            continue
        # transfers (including re-labelling a substitute already in the same DC)
        for src in world.warehouses:
            if src == wh and not is_sub:
                continue
            lane_cost, lead = (0.0, 0) if src == wh else (world.lanes[(src, wh)].cost_per_unit, world.lanes[(src, wh)].lead_time_days)
            if lead > need_by_day:
                continue
            spare = world.transferable(s, src, need_by_day)
            if src == wh:  # same DC substitute: spare stock of the substitute at this DC
                spare = world.transferable(s, wh, need_by_day)
            if spare > 0:
                opts.append(Option("TRANSFER", s, src, lead, lane_cost, 0.0, 1, spare, is_sub))
        # purchase orders
        for sup in world.suppliers.values():
            if s not in sup.skus or not sup.approved:
                continue
            unit = world.skus[s].unit_cost
            if sup.lead_time_days <= need_by_day:
                opts.append(Option("NEW_PO", s, sup.id, sup.lead_time_days, unit, FIXED_ORDER_COST, sup.moq, sup.max_order_qty, is_sub))
            if sup.expedite_lead_time_days <= need_by_day:
                opts.append(Option("EXPEDITE_PO", s, sup.id, sup.expedite_lead_time_days, unit + sup.expedite_premium, FIXED_ORDER_COST, sup.moq, sup.max_order_qty, is_sub))
    return opts


def optimize_replenishment(
    world: World,
    sku: str,
    warehouse: str,
    shortage_units: int,
    need_by_day: int,
    allow_substitutes: bool = False,
    unavailable: tuple[tuple[str, str], ...] = (),  # (supplier_id, sku) pairs that cannot ship
    time_limit_s: float = 2.0,
) -> Plan:
    if shortage_units <= 0:
        return Plan("NO_SHORTAGE", [], 0, 0, 0.0, 0)
    opts = [o for o in candidate_options(world, sku, warehouse, need_by_day, allow_substitutes) if (o.source, o.sku) not in {tuple(u) for u in unavailable}]

    m = cp_model.CpModel()
    qty, opened = [], []
    for i, o in enumerate(opts):
        q = m.NewIntVar(0, o.max_qty, f"q{i}")
        y = m.NewBoolVar(f"y{i}")
        m.Add(q >= o.min_qty).OnlyEnforceIf(y)
        m.Add(q == 0).OnlyEnforceIf(y.Not())
        qty.append(q)
        opened.append(y)
    uncovered = m.NewIntVar(0, shortage_units, "uncovered")
    m.Add(sum(qty) + uncovered >= shortage_units)

    unit_cost = world.skus[sku].unit_cost
    cost_terms = []
    for o, q, y in zip(opts, qty, opened):
        per_unit = o.unit_cost + (SUBSTITUTION_PENALTY if o.substitute else 0.0)
        cost_terms.append(int(round(per_unit * SCALE)) * q)
        cost_terms.append(int(round(o.fixed_cost * SCALE)) * y)
    cost_terms.append(int(round(unit_cost * STOCKOUT_PENALTY_MULT * SCALE)) * uncovered)
    m.Minimize(sum(cost_terms))

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = time_limit_s
    solver.parameters.num_workers = 4
    status = solver.Solve(m)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return Plan("INFEASIBLE", [], 0, shortage_units, 0.0, len(opts))

    actions = []
    for o, q in zip(opts, qty):
        v = solver.Value(q)
        if v > 0:
            cost = v * o.unit_cost + o.fixed_cost
            actions.append(PlannedAction(o.kind, o.sku, o.source, warehouse, v, o.lead_time_days, cost, o.substitute))
    unc = solver.Value(uncovered)
    covered = sum(a.qty for a in actions)
    total = sum(a.cost for a in actions)
    return Plan("OPTIMAL" if unc == 0 else "PARTIAL", actions, covered, unc, total, len(opts))
