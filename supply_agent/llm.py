"""Model gateway: one call interface, usage/cost accounting, and record/replay.

Modes
  live    - call the API
  record  - call the API and store every response in a cassette
  replay  - serve responses from the cassette only (free, deterministic, CI-safe)
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

import anthropic
from anthropic.types import Message

# USD per 1M tokens. Versioned: update together with PRICE_TABLE_VERSION.
PRICE_TABLE_VERSION = "2026-11-03"
PRICES = {
    "claude-haiku-5-5": {"in": 0.10, "out": 0.50},
    "claude-sonnet-5-5": {"in": 2.00, "out": 10.00},
    "claude-opus-5-5": {"in": 4.00, "out": 20.00},
}
CACHE_WRITE_MULT = 1.25
CACHE_READ_MULT = 0.10

CASSETTE_DIR = Path(__file__).resolve().parent.parent / "evals" / "cassettes"


@dataclass
class CallRecord:
    model: str
    latency_ms: float
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float
    replayed: bool


def cost_of(model: str, usage) -> float:
    p = PRICES[model]
    inp = usage.input_tokens or 0
    cr = getattr(usage, "cache_read_input_tokens", 0) or 0
    cw = getattr(usage, "cache_creation_input_tokens", 0) or 0
    out = usage.output_tokens or 0
    return (inp * p["in"] + cw * p["in"] * CACHE_WRITE_MULT + cr * p["in"] * CACHE_READ_MULT + out * p["out"]) / 1e6


@dataclass
class Gateway:
    mode: str = field(default_factory=lambda: os.environ.get("LLM_MODE", "replay"))
    calls: list[CallRecord] = field(default_factory=list)

    def __post_init__(self):
        # strip(): a key exported with a trailing newline produces an illegal HTTP header
        key = (os.environ.get("ANTHROPIC_API_KEY") or "").strip() or None
        self._client = anthropic.Anthropic(api_key=key, max_retries=3, timeout=120.0) if self.mode != "replay" else None
        CASSETTE_DIR.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _key(req: dict) -> str:
        return hashlib.sha256(json.dumps(req, sort_keys=True, default=str).encode()).hexdigest()[:24]

    def create(self, **req) -> Message:
        key = self._key(req)
        path = CASSETTE_DIR / f"{key}.json"
        if self.mode == "replay":
            if not path.exists():
                raise RuntimeError(f"No cassette for request {key}; run with LLM_MODE=record first.")
            blob = json.loads(path.read_text())
            msg = Message.model_validate(blob["response"])
            latency = blob["latency_ms"]
            replayed = True
        else:
            t0 = time.perf_counter()
            msg = self._client.messages.create(**req)
            latency = (time.perf_counter() - t0) * 1000
            replayed = False
            if self.mode == "record":
                path.write_text(json.dumps({"latency_ms": latency, "response": msg.to_dict()}))
        rec = CallRecord(
            model=req["model"], latency_ms=latency,
            input_tokens=msg.usage.input_tokens or 0, output_tokens=msg.usage.output_tokens or 0,
            cache_read_tokens=getattr(msg.usage, "cache_read_input_tokens", 0) or 0,
            cache_write_tokens=getattr(msg.usage, "cache_creation_input_tokens", 0) or 0,
            cost_usd=cost_of(req["model"], msg.usage), replayed=replayed,
        )
        self.calls.append(rec)
        return msg
