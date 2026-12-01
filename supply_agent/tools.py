"""Tool contracts exposed to the agent.

Every tool validates its arguments with Pydantic and returns JSON. Invalid
arguments come back to the model as an error tool_result (and are counted as a
tool-call error in evaluation) instead of crashing the run.
"""

from __future__ import annotations

import datetime as dt
import json
from enum import Enum
from typing import Any, Callable

from pydantic import BaseModel, Field, ValidationError

from .solver import optimize_replenishment
from .world import HORIZON_DAYS, World

TODAY = dt.date(2026, 3, 2)


def day_to_date(day: int) -> str:
    return (TODAY + dt.timedelta(days=day)).isoformat()


class ToolError(Exception):
    pass


# --------------------------------------------------------------------------- args
class SearchSkus(BaseModel):
    query: str = Field(description="Product name, partial name or SKU id, e.g. 'cold brew' or 'SKU-401'.")


class FindPurchaseOrders(BaseModel):
    sku: str | None = Field(default=None, description="SKU id filter.")
    warehouse: str | None = Field(default=None, description="Warehouse id filter, e.g. WH-TX.")
    supplier: str | None = Field(default=None, description="Supplier id filter, e.g. SUP-BRAVO.")


class SkuAtWarehouse(BaseModel):
    sku: str
    warehouse: str


class PoChange(BaseModel):
    po_id: str
    new_eta_day: int | None = Field(default=None, description="New arrival as days from today (today = day 0).")
    new_qty: int | None = Field(default=None, ge=0, description="New confirmed quantity.")
    cancel: bool = False


class ProjectInventory(BaseModel):
    sku: str
    warehouse: str
    po_changes: list[PoChange] = Field(default_factory=list, description="Changes reported by the supplier / event.")
    demand_multiplier: float = Field(default=1.0, gt=0, le=10, description="1.4 means demand is 40% higher than forecast.")


class SupplyOptions(BaseModel):
    sku: str
    warehouse: str
    need_by_day: int = Field(ge=0, le=HORIZON_DAYS)
    allow_substitutes: bool = False


class UnavailableSupply(BaseModel):
    supplier_id: str
    sku: str


class Optimize(BaseModel):
    sku: str
    warehouse: str
    shortage_units: int = Field(ge=0, description="Units needed to stay at or above safety stock, from project_inventory.")
    need_by_day: int = Field(ge=0, le=HORIZON_DAYS, description="First breach day, from project_inventory.")
    allow_substitutes: bool = False
    unavailable_supply: list[UnavailableSupply] = Field(default_factory=list, description="Supplier/SKU pairs that cannot ship (e.g. production stopped).")
    demand_multiplier: float = Field(default=1.0, gt=0, le=10)


class ExceptionType(str, Enum):
    SUPPLIER_DELAY = "SUPPLIER_DELAY"
    SUPPLIER_SHORTFALL = "SUPPLIER_SHORTFALL"
    DEMAND_SPIKE = "DEMAND_SPIKE"
    PRODUCTION_STOPPAGE = "PRODUCTION_STOPPAGE"
    INFORMATIONAL = "INFORMATIONAL"


class Severity(str, Enum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    NONE = "NONE"


class ActionKind(str, Enum):
    TRANSFER = "TRANSFER"
    NEW_PO = "NEW_PO"
    EXPEDITE_PO = "EXPEDITE_PO"


class ErpUpdate(BaseModel):
    po_id: str
    field: str = Field(description="eta_day | qty | status")
    new_value: str


class ProposedAction(BaseModel):
    kind: ActionKind
    sku: str
    source: str = Field(description="Source warehouse id (TRANSFER) or supplier id (PO).")
    destination: str
    qty: int = Field(gt=0)


class Resolution(BaseModel):
    exception_type: ExceptionType
    severity: Severity
    sku: str | None = None
    warehouse: str | None = None
    erp_updates: list[ErpUpdate] = Field(default_factory=list)
    actions: list[ProposedAction] = Field(default_factory=list)
    requires_approval: bool
    rationale: str = Field(description="2-4 sentences citing the numbers returned by tools.")
    evidence: list[str] = Field(default_factory=list, description="Record ids used, e.g. PO ids, plan ids.")


# ---------------------------------------------------------------------- executor
class ToolBox:
    """Binds tool implementations to one immutable world snapshot."""

    def __init__(self, world: World):
        self.world = world
        self.plans: dict[str, dict] = {}
        self.resolution: Resolution | None = None

    # -- helpers
    def _check(self, sku: str | None = None, wh: str | None = None, po: str | None = None) -> None:
        if sku is not None and sku not in self.world.skus:
            raise ToolError(f"Unknown sku '{sku}'. Use search_skus to find the id.")
        if wh is not None and wh not in self.world.warehouses:
            raise ToolError(f"Unknown warehouse '{wh}'. Valid: {sorted(self.world.warehouses)}")
        if po is not None and po not in self.world.open_pos:
            raise ToolError(f"Unknown purchase order '{po}'. Use find_purchase_orders.")

    def _po_view(self, po) -> dict:
        return {"po_id": po.id, "sku": po.sku, "supplier": po.supplier, "warehouse": po.warehouse,
                "qty": po.qty, "eta_day": po.eta_day, "eta_date": day_to_date(po.eta_day)}

    def _apply(self, sku: str, wh: str, changes: list[PoChange], mult: float) -> World:
        w = self.world.copy()
        for c in changes:
            self._check(po=c.po_id)
            po = w.open_pos[c.po_id]
            if po.sku != sku or po.warehouse != wh:
                raise ToolError(f"{c.po_id} is for {po.sku} at {po.warehouse}, not {sku} at {wh}.")
            if c.cancel:
                del w.open_pos[c.po_id]
                continue
            if c.new_eta_day is not None:
                po.eta_day = c.new_eta_day
            if c.new_qty is not None:
                po.qty = c.new_qty
        w.positions[(sku, wh)].daily_demand *= mult
        return w

    def _status(self, w: World, sku: str, wh: str) -> dict:
        first, short = w.shortage(sku, wh)
        pos = w.positions[(sku, wh)]
        proj = w.projection(sku, wh)
        return {
            "sku": sku, "warehouse": wh, "on_hand": pos.on_hand, "safety_stock": pos.safety_stock,
            "daily_demand": round(pos.daily_demand, 1),
            "inbound": [self._po_view(p) for p in w.inbound(sku, wh)],
            "first_breach_day": first,
            "first_breach_date": day_to_date(first) if first else None,
            "shortage_units": short,
            "min_projected_inventory": int(min(proj)),
            "horizon_days": HORIZON_DAYS,
        }

    # -- tools
    def search_skus(self, a: SearchSkus) -> Any:
        q = a.query.lower()
        toks = [t for t in q.replace("-", " ").split() if t]
        hits = [
            {"sku": s.id, "name": s.name, "unit_cost": s.unit_cost, "substitutes": list(s.substitutes)}
            for s in self.world.skus.values()
            if q in s.id.lower() or all(t in s.name.lower() or t in s.id.lower() for t in toks)
        ]
        return hits or {"matches": [], "hint": "No match. Try fewer words."}

    def find_purchase_orders(self, a: FindPurchaseOrders) -> Any:
        self._check(sku=a.sku, wh=a.warehouse)
        rows = [self._po_view(p) for p in self.world.open_pos.values()
                if (a.sku is None or p.sku == a.sku) and (a.warehouse is None or p.warehouse == a.warehouse)
                and (a.supplier is None or p.supplier == a.supplier)]
        return rows

    def get_inventory_position(self, a: SkuAtWarehouse) -> Any:
        self._check(sku=a.sku, wh=a.warehouse)
        return self._status(self.world, a.sku, a.warehouse)

    def project_inventory(self, a: ProjectInventory) -> Any:
        self._check(sku=a.sku, wh=a.warehouse)
        w = self._apply(a.sku, a.warehouse, a.po_changes, a.demand_multiplier)
        return self._status(w, a.sku, a.warehouse)

    def list_supply_options(self, a: SupplyOptions) -> Any:
        from .solver import candidate_options
        self._check(sku=a.sku, wh=a.warehouse)
        return [o.__dict__ for o in candidate_options(self.world, a.sku, a.warehouse, a.need_by_day, a.allow_substitutes)]

    def optimize_replenishment(self, a: Optimize) -> Any:
        self._check(sku=a.sku, wh=a.warehouse)
        w = self.world
        if a.demand_multiplier != 1.0:
            w = self._apply(a.sku, a.warehouse, [], a.demand_multiplier)
        plan = optimize_replenishment(
            w, a.sku, a.warehouse, a.shortage_units, a.need_by_day, a.allow_substitutes,
            tuple((u.supplier_id, u.sku) for u in a.unavailable_supply),
        )
        pid = f"PLAN-{len(self.plans) + 1}"
        d = {"plan_id": pid, **plan.to_dict()}
        self.plans[pid] = d
        return d

    def submit_resolution(self, a: Resolution) -> Any:
        for act in a.actions:
            self._check(sku=act.sku, wh=act.destination)
        self.resolution = a
        return {"status": "received", "requires_approval": a.requires_approval}

    # -- registry
    SPECS: dict[str, tuple[type[BaseModel], str]] = {
        "search_skus": (SearchSkus, "Find SKU ids by product name or id."),
        "find_purchase_orders": (FindPurchaseOrders, "List open purchase orders, optionally filtered by sku, warehouse and supplier."),
        "get_inventory_position": (SkuAtWarehouse, "Current ERP inventory position for a SKU at a warehouse, with inbound POs and projected safety-stock breach over the planning horizon."),
        "project_inventory": (ProjectInventory, "What-if projection: apply PO changes (new ETA, new qty, cancellation) and/or a demand multiplier, and return the first safety-stock breach day and shortage units."),
        "list_supply_options": (SupplyOptions, "List feasible supply options (transfers, new or expedited POs, optional substitutes) that can arrive by need_by_day."),
        "optimize_replenishment": (Optimize, "Run the MILP solver to get the cost-optimal mix of transfers and POs that covers the shortage by need_by_day. Always use this to decide quantities."),
        "submit_resolution": (Resolution, "Submit the final resolution. Call exactly once, as the last step."),
    }

    def schemas(self) -> list[dict]:
        out = []
        for name, (model, desc) in self.SPECS.items():
            schema = model.model_json_schema()
            schema.pop("title", None)
            out.append({"name": name, "description": desc, "input_schema": schema})
        return out

    def call(self, name: str, args: dict) -> tuple[str, bool]:
        """Returns (json text, is_error)."""
        if name not in self.SPECS:
            return json.dumps({"error": f"Unknown tool {name}"}), True
        model, _ = self.SPECS[name]
        try:
            parsed = model.model_validate(args)
            fn: Callable = getattr(self, name)
            return json.dumps(fn(parsed), default=str), False
        except ValidationError as e:
            return json.dumps({"error": "invalid arguments", "details": json.loads(e.json(include_url=False))}), True
        except ToolError as e:
            return json.dumps({"error": str(e)}), True
