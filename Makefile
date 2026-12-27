UV ?= uv
ENV_TITLE = Secrets for argus-scout: copy to .env beside scout.yaml

.PHONY: help install lint format test build clean docs env-example

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install:  ## Create venv and install with test extras
	$(UV) venv
	$(UV) pip install -e ".[dev]"

lint:  ## Ruff check + format check
	$(UV)x ruff@0.15.16 check src/ tests/
	$(UV)x ruff@0.15.16 format --check src/ tests/

format:  ## Ruff autoformat + autofix
	$(UV)x ruff@0.15.16 format src/ tests/
	$(UV)x ruff@0.15.16 check --fix src/ tests/

test:  ## Run the test suite
	$(UV) run --no-sync pytest --tb=short -q

docs:  ## Regenerate docs/cli.md (Typer) and docs/config.md (the config schema); CI and a test fail if they drift
	$(UV) pip install -e ".[cli]"
	mkdir -p docs
	$(UV) run --no-sync python -m typer argus_scout.cli utils docs --name argus-scout --output docs/cli.md
	$(UV) run --no-sync python -m argus_scout.configdoc docs/config.md

env-example:  ## Regenerate both .env.example files from argus_scout.declared (CHECK=--check only compares, as CI does)
	$(UV) run --no-sync python -m argus_cortex.settings --env-example argus_scout.declared:SETTINGS --out src/argus_scout/examples/env.example --title "$(ENV_TITLE)" $(CHECK)
	$(UV) run --no-sync python -m argus_cortex.settings --env-example argus_scout.declared:QUICKSTART_SETTINGS --out deploy/quickstart/config/.env.example --title "$(ENV_TITLE)" $(CHECK)

build:  ## Build sdist + wheel
	$(UV) build

clean:  ## Remove build + cache artifacts
	rm -rf dist build .venv *.egg-info .pytest_cache .ruff_cache src/argus_scout/_version.py
