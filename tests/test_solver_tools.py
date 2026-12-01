from supply_agent.solver import optimize_replenishment
from supply_agent.tools import ToolBox
from supply_agent.world import build_world

W = build_world()


def test_baseline_world_has_no_breach():
    assert all(W.shortage(s, wh)[0] is None for (s, wh) in W.positions)


def test_solver_respects_moq_and_source_safety_stock():
    w = W.copy()
    po = w.open_pos["PO-1013"]
    po.eta_day += 12
    first, short = w.shortage(po.sku, po.warehouse)
    plan = optimize_replenishment(W, po.sku, po.warehouse, short, first)
    for a in plan.actions:
        if a.kind == "TRANSFER":
            assert a.qty <= W.transferable(a.sku, a.source, first)
        else:
            sup = W.suppliers[a.source]
            assert sup.approved and sup.moq <= a.qty <= sup.max_order_qty
            assert a.arrival_day <= first


def test_solver_never_uses_unapproved_supplier():
    for (sku, wh) in W.positions:
        plan = optimize_replenishment(W, sku, wh, 5000, 14)
        assert all(W.suppliers.get(a.source) is None or W.suppliers[a.source].approved for a in plan.actions)


def test_invalid_tool_args_return_error_not_exception():
    box = ToolBox(W)
    out, is_err = box.call("get_inventory_position", {"sku": "SKU-999", "warehouse": "WH-TX"})
    assert is_err and "Unknown sku" in out
    out, is_err = box.call("optimize_replenishment", {"sku": "SKU-101"})
    assert is_err and "invalid arguments" in out


def test_project_inventory_rejects_po_for_other_location():
    box = ToolBox(W)
    out, is_err = box.call("project_inventory", {"sku": "SKU-101", "warehouse": "WH-TX", "po_changes": [{"po_id": "PO-1001", "cancel": True}]})
    assert is_err
