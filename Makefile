PY ?= .venv/bin/python

setup:
	python3 -m venv .venv && $(PY) -m pip install -r requirements.txt

test:
	$(PY) -m pytest -q tests

# Free, deterministic: replays recorded model responses (no API key needed)
demo:
	$(PY) -m evals.run_eval --name demo-replay --policy v2 --routing small --mode replay --dataset evals/data/hard_holdout.jsonl

# Live: calls the Anthropic API (needs ANTHROPIC_API_KEY), records new cassettes
eval:
	LLM_MODE=record $(PY) -m evals.run_eval --name live-$(shell date +%Y%m%d-%H%M) --policy v2 --routing small --mode record

datasets:
	$(PY) -m evals.scenarios && $(PY) -m evals.hard_scenarios

report:
	$(PY) -m evals.report
