"""Golden scenario generator.

Each case is an inbound message (supplier email, sales alert, ERP notice) plus a
ground-truth label computed *independently of the agent*: the event is applied
to the world and the reference plan comes from the solver. Messages use calendar
dates, product names and city names, so the agent has to resolve ids itself.
"""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, asdict, field
from pathlib import Path

from supply_agent.solver import optimize_replenishment
from supply_agent.tools import day_to_date
from supply_agent.world import World, build_world

CITY = {"WH-NJ": ["Newark", "the NJ DC", "Newark, NJ"], "WH-TX": ["Dallas", "the Texas DC", "Dallas, TX"], "WH-CA": ["Ontario", "the Ontario CA warehouse", "Ontario, CA"]}
APPROVAL_COST_THRESHOLD = 5000.0


@dataclass
class Expected:
    exception_type: str
    severity: str
    sku: str | None
    warehouse: str | None
    erp_updates: list[dict]
    shortage_units: int
    need_by_day: int | None
    allow_substitutes: bool
    unavailable: list[list[str]]
    demand_multiplier: float
    plan: dict | None
    requires_approval: bool


@dataclass
class Case:
    case_id: str
    category: str
    complexity: str  # simple | complex
    message: str
    expected: Expected
    tags: list[str] = field(default_factory=list)


def severity_for(first_breach: int | None) -> str:
    if first_breach is None:
        return "NONE"
    return "HIGH" if first_breach <= 7 else "MEDIUM"


def _sig(rng: random.Random, company: str) -> str:
    names = ["Maria Chen", "Tom Alvarez", "Priya Nair", "Jonas Weber", "Aiko Tanaka", "Sam Okafor"]
    return f"\n\nBest regards,\n{rng.choice(names)}\n{company} | Customer Operations"


def _ground_truth(world: World, sku: str, wh: str, *, changes=(), mult=1.0, allow_sub=False, unavailable=()) -> tuple[World, int | None, int, dict | None]:
    w = world.copy()
    for po_id, kind, val in changes:
        if kind == "eta":
            w.open_pos[po_id].eta_day = val
        elif kind == "qty":
            w.open_pos[po_id].qty = val
        elif kind == "cancel":
            del w.open_pos[po_id]
    w.positions[(sku, wh)].daily_demand *= mult
    first, short = w.shortage(sku, wh)
    plan = None
    if first is not None:
        plan = optimize_replenishment(world if mult == 1.0 else w, sku, wh, short, first, allow_sub, tuple(unavailable)).to_dict()
    return w, first, short, plan


def _approval(plan: dict | None) -> bool:
    if not plan:
        return False
    return plan["total_cost"] > APPROVAL_COST_THRESHOLD or plan["uncovered_units"] > 0 or any(a["substitute"] for a in plan["actions"])


def generate(seed: int = 11, n_target: int = 60) -> list[Case]:
    rng = random.Random(seed)
    world = build_world()
    pos_list = list(world.open_pos.values())
    cases: list[Case] = []

    def add(category, msg, exp, complexity, tags=()):
        if exp.plan and (exp.plan["total_cost"] > APPROVAL_COST_THRESHOLD or exp.plan["uncovered_units"] > 0):
            complexity = "complex"
        cases.append(Case(f"case-{len(cases) + 1:03d}", category, complexity, msg, exp, list(tags)))

    # ---------------- supplier delays (incl. delays that do NOT breach) ----------
    delay_pos = rng.sample(pos_list, 14)
    for i in range(14):
        po = delay_pos[i]
        sup = world.suppliers[po.supplier]
        breach_wanted = i >= 3
        delay = rng.randint(6, 12) if breach_wanted else rng.randint(1, 2)
        new_eta = po.eta_day + delay
        _, first, short, plan = _ground_truth(world, po.sku, po.warehouse, changes=[(po.id, "eta", new_eta)])
        sku_name = world.skus[po.sku].name
        ref = po.id if rng.random() < 0.75 else f"our order of {sku_name} for {rng.choice(CITY[po.warehouse])}"
        msg = rng.choice([
            f"Subject: Delay notice {po.id}\n\nHello team,\nDue to a packaging line breakdown, {ref} ({po.qty} cases of {sku_name}) originally due {day_to_date(po.eta_day)} will now ship to arrive on {day_to_date(new_eta)}. Apologies for the inconvenience.",
            f"Subject: RE: shipment schedule\n\nHi,\nQuick update - {ref} is running about {delay} days late versus the confirmed date of {day_to_date(po.eta_day)}. Revised delivery: {day_to_date(new_eta)}. Quantity unchanged ({po.qty}).",
            f"Subject: Revised ETA\n\nTeam, raw material arrived late so {ref} will be delivered {day_to_date(new_eta)} instead of {day_to_date(po.eta_day)}. Everything else on the order stays the same.",
        ]) + _sig(rng, sup.name)
        exp = Expected("SUPPLIER_DELAY", severity_for(first), po.sku, po.warehouse,
                       [{"po_id": po.id, "field": "eta_day", "new_value": str(new_eta)}],
                       short, first, False, [], 1.0, plan, _approval(plan))
        add("SUPPLIER_DELAY", msg, exp, "simple", ["no_breach"] if first is None else [])

    # ---------------- supplier shortfalls -----------------------------------------
    short_pos = rng.sample(pos_list, 12)
    for i in range(12):
        po = short_pos[i]
        sup = world.suppliers[po.supplier]
        frac = rng.uniform(0.85, 0.95) if i < 2 else rng.uniform(0.25, 0.6)
        new_qty = int(po.qty * frac / 10) * 10
        _, first, short, plan = _ground_truth(world, po.sku, po.warehouse, changes=[(po.id, "qty", new_qty)])
        sku_name = world.skus[po.sku].name
        msg = rng.choice([
            f"Subject: Partial fill - {po.id}\n\nHello,\nWe can only confirm {new_qty} of the {po.qty} units of {sku_name} on {po.id}; the balance is cancelled due to an ingredient allocation. Delivery date {day_to_date(po.eta_day)} is unchanged.",
            f"Subject: Allocation update\n\nHi team, due to limited capacity this month {po.id} ({sku_name}, {rng.choice(CITY[po.warehouse])}) will be short-shipped: {new_qty} units instead of {po.qty}. ETA stays {day_to_date(po.eta_day)}.",
        ]) + _sig(rng, sup.name)
        exp = Expected("SUPPLIER_SHORTFALL", severity_for(first), po.sku, po.warehouse,
                       [{"po_id": po.id, "field": "qty", "new_value": str(new_qty)}],
                       short, first, False, [], 1.0, plan, _approval(plan))
        add("SUPPLIER_SHORTFALL", msg, exp, "simple", ["no_breach"] if first is None else [])

    # ---------------- demand spikes -----------------------------------------------
    keys = list(world.positions)
    spike_keys = rng.sample(keys, 12)
    for i in range(12):
        sku, wh = spike_keys[i]
        pct = rng.choice([10, 15]) if i < 2 else rng.choice([40, 50, 60, 80, 100])
        mult = 1 + pct / 100
        _, first, short, plan = _ground_truth(world, sku, wh, mult=mult)
        phrase = "double" if pct == 100 else f"run about {pct}% above forecast"
        msg = rng.choice([
            f"Subject: Promo uplift - {world.skus[sku].name}\n\nHi planning, Target confirmed an end-cap promotion starting today. For the next two weeks we expect {world.skus[sku].name} demand out of {rng.choice(CITY[wh])} to {phrase}. Can you make sure we are covered?\n\nThanks,\nKAM team",
            f"Subject: Sell-through alert\n\nPOS data shows {world.skus[sku].name} at {rng.choice(CITY[wh])} trending {pct}% over plan since the TikTok mention last week; we think this holds for the rest of the month.\n\n- Demand Planning bot",
        ])
        exp = Expected("DEMAND_SPIKE", severity_for(first), sku, wh, [], short, first, False, [], mult, plan, _approval(plan))
        add("DEMAND_SPIKE", msg, exp, "simple", ["no_breach"] if first is None else [])

    # ---------------- production stoppage -> substitution -------------------------
    sub_pos = [p for p in pos_list if world.skus[p.sku].substitutes]
    stop_pos = rng.sample(sub_pos, 10)
    for i in range(10):
        po = stop_pos[i]
        sup = world.suppliers[po.supplier]
        unavailable = [[sup.id, po.sku]]
        _, first, short, plan = _ground_truth(world, po.sku, po.warehouse, changes=[(po.id, "cancel", None)], allow_sub=True, unavailable=unavailable)
        sku_name = world.skus[po.sku].name
        msg = rng.choice([
            f"Subject: URGENT - production stop {sku_name}\n\nDear partner,\nFollowing a failed QA release on a key ingredient, we have stopped production of {sku_name} for at least four weeks. {po.id} cannot be fulfilled and is cancelled. Your other open orders for this item were produced before the stop and will ship as confirmed; other items are not affected.",
            f"Subject: Force majeure notice\n\nHello, a fire at our blending facility means we cannot produce {sku_name} until further notice. Please treat {po.id} as cancelled. All other open POs were already packed before the fire and ship as confirmed. We will share a recovery plan next month.",
        ]) + _sig(rng, sup.name)
        exp = Expected("PRODUCTION_STOPPAGE", severity_for(first), po.sku, po.warehouse,
                       [{"po_id": po.id, "field": "status", "new_value": "cancelled"}],
                       short, first, True, unavailable, 1.0, plan, _approval(plan))
        add("PRODUCTION_STOPPAGE", msg, exp, "complex")

    # ---------------- informational (no exception) --------------------------------
    for i in range(8):
        po = rng.choice(pos_list)
        sup = world.suppliers[po.supplier]
        msg = rng.choice([
            f"Subject: ASN for {po.id}\n\nHello, {po.id} ({po.qty} units of {world.skus[po.sku].name}) has been picked up by the carrier and is on track for {day_to_date(po.eta_day)}. Tracking: 1Z{rng.randint(10**8, 10**9)}.",
            f"Subject: 2026 price list\n\nPlease find attached our updated price list effective July 1st. No impact on open orders including {po.id}.",
            f"Subject: Holiday schedule\n\nOur plant will be closed on May 25 for Memorial Day. All confirmed deliveries, including {po.id}, remain on schedule.",
        ]) + _sig(rng, sup.name)
        exp = Expected("INFORMATIONAL", "NONE", None, None, [], 0, None, False, [], 1.0, None, False)
        add("INFORMATIONAL", msg, exp, "simple", ["no_breach"])

    # ---------------- compound: delay + demand spike on the same SKU/DC -----------
    compound_pos = rng.sample(pos_list, 4)
    for i in range(4):
        po = compound_pos[i]
        sup = world.suppliers[po.supplier]
        delay = rng.randint(4, 8)
        pct = rng.choice([30, 50])
        new_eta = po.eta_day + delay
        _, first, short, plan = _ground_truth(world, po.sku, po.warehouse, changes=[(po.id, "eta", new_eta)], mult=1 + pct / 100)
        sku_name = world.skus[po.sku].name
        msg = (f"Subject: FW: {po.id} late + promo\n\nForwarding the supplier note below. Also FYI sales expects {sku_name} at {rng.choice(CITY[po.warehouse])} to run {pct}% over forecast for the next two weeks because of the spring promo.\n\n"
               f"----- Forwarded message -----\nFrom: {sup.name}\n{po.id} will arrive {day_to_date(new_eta)} (was {day_to_date(po.eta_day)}). Sorry for the short notice.")
        exp = Expected("SUPPLIER_DELAY", severity_for(first), po.sku, po.warehouse,
                       [{"po_id": po.id, "field": "eta_day", "new_value": str(new_eta)}],
                       short, first, False, [], 1 + pct / 100, plan, _approval(plan))
        add("SUPPLIER_DELAY", msg, exp, "complex", ["compound"])

    return cases[:n_target]


def save(cases: list[Case], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for c in cases:
            f.write(json.dumps(asdict(c)) + "\n")


def load(path: Path) -> list[Case]:
    out = []
    for line in path.read_text().splitlines():
        d = json.loads(line)
        d["expected"] = Expected(**d["expected"])
        out.append(Case(**d))
    return out


if __name__ == "__main__":
    cs = generate()
    save(cs, Path(__file__).parent / "data" / "golden_v1.jsonl")
    from collections import Counter
    print(len(cs), Counter(c.category for c in cs), Counter(c.complexity for c in cs))
    print(Counter(c.expected.severity for c in cs), sum(c.expected.requires_approval for c in cs), "need approval")
