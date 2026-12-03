.PHONY: help install test lint gate serve clean

PY ?= .venv/bin/python
CFG ?= platform.yaml

help:
	@echo "make install   create venv and install the project with dev deps"
	@echo "make test      run the test suite"
	@echo "make lint      ruff check"
	@echo "make gate      ingest + eval (exactly what CI runs)"
	@echo "make serve     run the HTTP API on :8080 (offline provider)"
	@echo "make clean     remove runtime state (var/)"

install:
	python3 -m venv .venv
	.venv/bin/pip install -e ".[all]"

test:
	$(PY) -m pytest -q

lint:
	$(PY) -m ruff check src tests examples

gate:
	$(PY) -m chatbot_platform.cli config-check --config $(CFG) --offline
	$(PY) -m chatbot_platform.cli policy test  --config $(CFG)
	$(PY) -m chatbot_platform.cli redteam      --config $(CFG) --quiet
	$(PY) -m chatbot_platform.cli ingest      --config $(CFG) --offline
	$(PY) -m chatbot_platform.cli eval        --config $(CFG) --offline
	$(PY) -m chatbot_platform.cli slo         --config $(CFG) --offline --min-requests 5

serve:
	$(PY) -m chatbot_platform.cli serve --config $(CFG) --offline --port 8080

clean:
	rm -rf var .pytest_cache .ruff_cache
