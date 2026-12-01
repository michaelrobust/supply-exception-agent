# Changelog

## Dataset
- golden_v1 (pre-baseline fix): production-stoppage messages now state that the supplier's *other* open POs for the
  item still ship. Found in the smoke run: the large model read "cannot produce until further notice" as cancelling
  every PO for the SKU, which is a defensible reading - the label, not the agent, was ambiguous.

## Prompt / agent
- policy v1 -> v2 (golden_v1: 43.3% -> 100% task success). Root causes from failure-code clustering:
  F001 x12 (Haiku classified no-impact events as INFORMATIONAL - classifying by impact, not event),
  F014 x15 (approval rule only covered cost > $5k), F006 x9 (severity undefined), F007 x11 (substitutes
  outside stoppages, unset allow_substitutes on stoppages), F009 x2 (dates instead of day offsets).
- Model selection: Haiku-only matched Sonnet-only and routed on golden, hard-dev and holdout at ~1/19 of
  Sonnet's cost; triage routing removed from the shipped config.
- Ablation: no-solver variant (LLM chooses quantities) 90.0% golden / 97.5% holdout.

## Dataset
- hard_dev / hard_holdout: 10 adversarial families (injection, unapproved-supplier offers, corrections,
  foreign language, relative dates, buried changes, ...). Holdout run once after freezing v2 + Haiku.
