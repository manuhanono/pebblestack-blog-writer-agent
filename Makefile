.PHONY: help install install-gcp lint format test eval demo adk-web adk-run tf-fmt tf-validate check

PYTHON ?= python3
RUFF ?= uvx --offline ruff
TERRAFORM ?= terraform
ADK ?= adk

help:
	@echo "Available targets:"
	@echo "  install      Install package + dev dependencies with uv/pip"
	@echo "  install-gcp  Install optional GCP integration dependencies"
	@echo "  lint         Run ruff linter and format check"
	@echo "  format       Auto-format Python files with ruff"
	@echo "  test         Run pytest unit and integration suite"
	@echo "  eval         Run offline golden-dataset evaluation suite"
	@echo "  demo         Run deterministic offline CLI demo (HITL + PII + traces)"
	@echo "  adk-web      Start ADK web UI bound to 127.0.0.1:8000"
	@echo "  adk-run      Start ADK interactive CLI against app/"
	@echo "  tf-fmt       Check Terraform formatting"
	@echo "  tf-validate  Validate Terraform configuration"
	@echo "  check        Run lint, test, eval, and tf-fmt"

install:
	uv pip install -e ".[dev]"

install-gcp:
	uv pip install -e ".[gcp,dev]"

lint:
	$(RUFF) check app evals tests
	$(RUFF) format --check app evals tests

format:
	$(RUFF) check --fix app evals tests
	$(RUFF) format app evals tests

test:
	$(PYTHON) -m pytest

eval:
	$(PYTHON) -m evals.run_evals --output evals/latest_report.json

demo:
	$(PYTHON) -m app.cli demo

adk-web:
	$(ADK) web --host 127.0.0.1 --port 8000 .

adk-run:
	$(ADK) run app

tf-fmt:
	$(TERRAFORM) -chdir=deployment/terraform fmt -check -recursive

tf-validate:
	$(TERRAFORM) -chdir=deployment/terraform init -backend=false -input=false
	$(TERRAFORM) -chdir=deployment/terraform validate

check: lint test eval tf-fmt
