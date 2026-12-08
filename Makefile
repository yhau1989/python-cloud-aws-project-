PY ?= python
VENV ?= .venv
BIN := $(VENV)/bin

.PHONY: help install lint fmt test proto run grpc compose-up compose-down tf-check clean

help:
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "%-14s %s\n", $$1, $$2}'

install: ## create venv and install dev deps
	$(PY) -m venv $(VENV)
	$(BIN)/pip install -U pip
	$(BIN)/pip install -e ".[dev]"

lint: ## ruff check
	$(BIN)/ruff check src tests

fmt: ## ruff fix + format
	$(BIN)/ruff check --fix src tests
	$(BIN)/ruff format src tests

test: ## run test suite
	$(BIN)/pytest

test-cov: ## tests with coverage gate
	$(BIN)/pytest --cov=orderflow --cov-report=term-missing --cov-fail-under=80

proto: ## regenerate gRPC stubs
	$(BIN)/python -m grpc_tools.protoc -I proto \
		--python_out=src/orderflow/grpc_api \
		--grpc_python_out=src/orderflow/grpc_api \
		--pyi_out=src/orderflow/grpc_api proto/orderflow/v1/orders.proto
	$(BIN)/python scripts/fix_proto_imports.py

run: ## local REST API
	$(BIN)/uvicorn orderflow.api.app:create_app --factory --reload --port 8000

grpc: ## local gRPC server
	$(BIN)/python -m orderflow.grpc_api.server --port 50051

compose-up: ## mysql + redis + localstack
	docker compose up -d

compose-down:
	docker compose down -v

tf-check: ## terraform fmt + validate
	terraform -chdir=infra/terraform fmt -check -recursive
	terraform -chdir=infra/terraform init -backend=false -input=false
	terraform -chdir=infra/terraform validate

clean:
	rm -rf .pytest_cache .ruff_cache build dist *.egg-info
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
