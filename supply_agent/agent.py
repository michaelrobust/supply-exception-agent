"""Multi-step exception-handling agent with model routing and step tracing."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .llm import Gateway
from .tools import TODAY, ToolBox
from .world import HORIZON_DAYS, World

PROMPT_DIR = Path(__file__).parent / "prompts"

SMALL = "claude-haiku-5-5"
LARGE = "claude-sonnet-5-5"

TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "complexity": {"type": "string", "enum": ["simple", "complex"]},
        "reason": {"type": "string"},
    },
    "required": ["complexity", "reason"],
    "additionalProperties": False,
}
TRIAGE_PROMPT = (
    "Classify how hard this supply-chain message is to resolve.\n"
    "complex = more than one event in the message (e.g. a delay AND a demand change), a production stop / cancellation "
    "that may need substitute products, or an obviously large shortfall needing several sources.\n"
    "simple = one event on one SKU at one warehouse, or a purely informational message.\n\nMessage:\n"
)


def master_data(world: World) -> str:
    lines = ["Warehouses:"]
    lines += [f"- {w.id}: {w.name} ({w.region})" for w in world.warehouses.values()]
    lines.append("Suppliers:")
    lines += [f"- {s.id}: {s.name}; SKUs {', '.join(s.skus)}; approved={s.approved}" for s in world.suppliers.values()]
    lines.append("SKUs:")
    lines += [f"- {s.id}: {s.name}; substitutes {', '.join(s.substitutes) or 'none'}" for s in world.skus.values()]
    return "\n".join(lines)


def load_policy(version: str, world: World) -> str:
    text = (PROMPT_DIR / f"policy_{version}.md").read_text()
    return text.format(today=TODAY.isoformat(), horizon=HORIZON_DAYS, master_data=master_data(world))


@dataclass
class Step:
    step: int
    model: str
    latency_ms: float
    cost_usd: float
    tool_calls: list[dict] = field(default_factory=list)


@dataclass
class RunResult:
    case_id: str
    model: str
    routed_complexity: str | None
    resolution: dict | None
    steps: list[Step]
    tool_calls: int
    tool_errors: int
    submit_attempts: int
    latency_ms: float
    cost_usd: float
    stop: str  # submitted | no_submit | step_limit | tool_limit | error
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class AgentConfig:
    policy_version: str = "v1"
    routing: str = "routed"  # routed | small | large
    max_steps: int = 12
    max_tool_calls: int = 25
    small_effort: str = "low"
    large_effort: str = "medium"
    use_solver: bool = True


class ExceptionAgent:
    def __init__(self, world: World, gateway: Gateway, config: AgentConfig):
        self.world = world
        self.gw = gateway
        self.cfg = config
        self.system = load_policy(config.policy_version, world)

    def triage(self, message: str) -> tuple[str, float, float]:
        n0 = len(self.gw.calls)
        resp = self.gw.create(
            model=SMALL, max_tokens=300,
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": TRIAGE_SCHEMA}},
            messages=[{"role": "user", "content": TRIAGE_PROMPT + message}],
        )
        text = next(b.text for b in resp.content if b.type == "text")
        rec = self.gw.calls[n0]
        return json.loads(text)["complexity"], rec.latency_ms, rec.cost_usd

    def run(self, case_id: str, message: str) -> RunResult:
        t_start_cost = sum(c.cost_usd for c in self.gw.calls)
        routed = None
        triage_ms = 0.0
        if self.cfg.routing == "routed":
            routed, triage_ms, _ = self.triage(message)
            model = LARGE if routed == "complex" else SMALL
        else:
            model = SMALL if self.cfg.routing == "small" else LARGE
        effort = self.cfg.small_effort if model == SMALL else self.cfg.large_effort

        box = ToolBox(self.world)
        tools = box.schemas()
        if not self.cfg.use_solver:
            tools = [t for t in tools if t["name"] != "optimize_replenishment"]
        messages: list[dict] = [{"role": "user", "content": message}]
        steps: list[Step] = []
        n_tools = n_err = n_submit = 0
        stop = "step_limit"
        nudged = False
        latency = triage_ms
        try:
            for i in range(self.cfg.max_steps):
                n0 = len(self.gw.calls)
                resp = self.gw.create(
                    model=model, max_tokens=8000, system=self.system, tools=tools,
                    output_config={"effort": effort}, messages=messages,
                    cache_control={"type": "ephemeral"},  # auto-cache the growing prefix across steps
                )
                rec = self.gw.calls[n0]
                latency += rec.latency_ms
                step = Step(i + 1, model, rec.latency_ms, rec.cost_usd)
                steps.append(step)
                messages.append({"role": "assistant", "content": [b.to_dict() for b in resp.content]})
                uses = [b for b in resp.content if b.type == "tool_use"]
                if not uses:
                    if box.resolution is None and not nudged:
                        nudged = True
                        messages.append({"role": "user", "content": "You must finish by calling submit_resolution."})
                        continue
                    stop = "submitted" if box.resolution else "no_submit"
                    break
                results = []
                for u in uses:
                    n_tools += 1
                    if u.name == "submit_resolution":
                        n_submit += 1
                    out, is_err = box.call(u.name, u.input)
                    n_err += is_err
                    step.tool_calls.append({"name": u.name, "input": u.input, "is_error": is_err, "output": out[:2000]})
                    results.append({"type": "tool_result", "tool_use_id": u.id, "content": out, "is_error": is_err})
                messages.append({"role": "user", "content": results})
                if box.resolution is not None:
                    stop = "submitted"
                    break
                if n_tools >= self.cfg.max_tool_calls:
                    stop = "tool_limit"
                    break
            err = None
        except Exception as e:  # noqa: BLE001 - record and keep the eval running
            stop, err = "error", f"{type(e).__name__}: {e}"
        cost = sum(c.cost_usd for c in self.gw.calls) - t_start_cost
        return RunResult(
            case_id, model, routed, box.resolution.model_dump(mode="json") if box.resolution else None,
            steps, n_tools, n_err, n_submit, latency, cost, stop, err,
        )
