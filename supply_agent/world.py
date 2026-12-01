"""Deterministic synthetic supply chain world for a mid-size CPG brand.

The world is the single source of truth. The agent can only read it through
tools and can only *propose* actions; nothing here is ever mutated by the LLM.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, field, asdict

HORIZON_DAYS = 14  # exception-handling window; longer-range replenishment is a separate process


@dataclass(frozen=True)
class Warehouse:
    id: str
    name: str
    region: str


@dataclass(frozen=True)
class Sku:
    id: str
    name: str
    unit_cost: float
    shelf_life_days: int
    substitutes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Supplier:
    id: str
    name: str
    skus: tuple[str, ...]
    lead_time_days: int
    expedite_lead_time_days: int
    expedite_premium: float  # extra $/unit when expedited
    moq: int
    max_order_qty: int
    approved: bool = True


@dataclass(frozen=True)
class Lane:
    src: str
    dst: str
    cost_per_unit: float
    lead_time_days: int


@dataclass
class PurchaseOrder:
    id: str
    sku: str
    supplier: str
    warehouse: str
    qty: int
    eta_day: int


@dataclass
class Position:
    on_hand: int
    safety_stock: int
    daily_demand: float


@dataclass
class World:
    warehouses: dict[str, Warehouse]
    skus: dict[str, Sku]
    suppliers: dict[str, Supplier]
    lanes: dict[tuple[str, str], Lane]
    positions: dict[tuple[str, str], Position]  # (sku, warehouse)
    open_pos: dict[str, PurchaseOrder]
    quality_holds: set[str] = field(default_factory=set)  # SKUs that cannot ship

    def copy(self) -> "World":
        return World(
            warehouses=dict(self.warehouses),
            skus=dict(self.skus),
            suppliers=dict(self.suppliers),
            lanes=dict(self.lanes),
            positions={k: Position(**asdict(v)) for k, v in self.positions.items()},
            open_pos={k: PurchaseOrder(**asdict(v)) for k, v in self.open_pos.items()},
            quality_holds=set(self.quality_holds),
        )

    # ---- derived quantities -------------------------------------------------
    def inbound(self, sku: str, wh: str) -> list[PurchaseOrder]:
        return sorted(
            (po for po in self.open_pos.values() if po.sku == sku and po.warehouse == wh),
            key=lambda p: p.eta_day,
        )

    def projection(self, sku: str, wh: str, horizon: int = HORIZON_DAYS) -> list[float]:
        """End-of-day inventory for days 1..horizon given open POs."""
        pos = self.positions[(sku, wh)]
        inv = float(pos.on_hand)
        arrivals: dict[int, int] = {}
        for po in self.inbound(sku, wh):
            arrivals[po.eta_day] = arrivals.get(po.eta_day, 0) + po.qty
        out = []
        for day in range(1, horizon + 1):
            inv += arrivals.get(day, 0)
            inv -= pos.daily_demand
            out.append(inv)
        return out

    def shortage(self, sku: str, wh: str, horizon: int = HORIZON_DAYS) -> tuple[int | None, int]:
        """(first day inventory drops below safety stock, units needed to stay at/above it)."""
        pos = self.positions[(sku, wh)]
        proj = self.projection(sku, wh, horizon)
        first = None
        worst = 0.0
        for day, inv in enumerate(proj, start=1):
            gap = pos.safety_stock - inv
            if gap > 0:
                if first is None:
                    first = day
                worst = max(worst, gap)
        return first, int(round(worst))

    def transferable(self, sku: str, src: str, by_day: int) -> int:
        """Units a source warehouse can give up without itself breaching safety stock."""
        proj = self.projection(sku, src)
        pos = self.positions[(sku, src)]
        floor = min(proj)  # lowest point over the horizon
        free_now = min(pos.on_hand - pos.safety_stock, floor - pos.safety_stock)
        return max(0, int(free_now))


def build_world(seed: int = 7) -> World:
    rng = random.Random(seed)
    warehouses = {
        "WH-NJ": Warehouse("WH-NJ", "Newark DC", "US-East"),
        "WH-TX": Warehouse("WH-TX", "Dallas DC", "US-Central"),
        "WH-CA": Warehouse("WH-CA", "Ontario DC", "US-West"),
    }
    skus = {
        "SKU-101": Sku("SKU-101", "Protein Bar Chocolate 12ct", 14.0, 270, ("SKU-102",)),
        "SKU-102": Sku("SKU-102", "Protein Bar Peanut 12ct", 14.0, 270, ("SKU-101",)),
        "SKU-201": Sku("SKU-201", "Electrolyte Drink Lemon 6pk", 9.5, 365, ("SKU-202",)),
        "SKU-202": Sku("SKU-202", "Electrolyte Drink Berry 6pk", 9.5, 365, ("SKU-201",)),
        "SKU-301": Sku("SKU-301", "Oat Granola 500g", 6.0, 180, ()),
        "SKU-401": Sku("SKU-401", "Cold Brew Concentrate 1L", 11.0, 120, ("SKU-402",)),
        "SKU-402": Sku("SKU-402", "Cold Brew Decaf 1L", 11.0, 120, ("SKU-401",)),
        "SKU-501": Sku("SKU-501", "Collagen Powder 300g", 22.0, 540, ()),
    }
    suppliers = {
        "SUP-ALPHA": Supplier("SUP-ALPHA", "Alpha Co-Packers", ("SKU-101", "SKU-102", "SKU-301"), 14, 6, 1.8, 500, 6000),
        "SUP-BRAVO": Supplier("SUP-BRAVO", "Bravo Beverages", ("SKU-201", "SKU-202", "SKU-401", "SKU-402"), 12, 5, 1.2, 800, 8000),
        "SUP-CEDAR": Supplier("SUP-CEDAR", "Cedar Nutrition", ("SKU-501", "SKU-101"), 18, 8, 3.5, 300, 3000),
        "SUP-DELTA": Supplier("SUP-DELTA", "Delta Foods (onboarding)", ("SKU-301", "SKU-201"), 10, 4, 0.9, 400, 5000, approved=False),
    }
    lanes = {}
    wh_ids = list(warehouses)
    base = {("WH-NJ", "WH-TX"): (0.85, 3), ("WH-TX", "WH-CA"): (0.95, 3), ("WH-NJ", "WH-CA"): (1.40, 5)}
    for (a, b), (cost, lt) in base.items():
        lanes[(a, b)] = Lane(a, b, cost, lt)
        lanes[(b, a)] = Lane(b, a, cost, lt)

    # Lean, realistic inventory: each DC holds safety stock + cover until its next
    # inbound PO + a small buffer, so a late or short PO quickly becomes a real risk.
    positions = {}
    open_pos = {}
    n = 1
    for sku in skus:
        sup = next(s for s in suppliers.values() if sku in s.skus and s.approved)
        for wh in wh_ids:
            demand = round(rng.uniform(40, 160), 1)
            ss_days = rng.choice([5, 6, 7])
            eta = rng.randint(4, 8)
            on_hand_days = ss_days + eta + rng.uniform(1.0, 3.0)
            positions[(sku, wh)] = Position(int(demand * on_hand_days), int(demand * ss_days), demand)
            qty = max(sup.moq, int(demand * rng.uniform(12, 18) / 50) * 50)
            po = PurchaseOrder(f"PO-{1000 + n}", sku, sup.id, wh, qty, eta)
            open_pos[po.id] = po
            n += 1
    return World(warehouses, skus, suppliers, lanes, positions, open_pos)
