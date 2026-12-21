.PHONY: help test-go test-unit test-integration test-security test-all-live lint-py lint-go lint-sh lint

REPORT_DIR ?= reports

help:
	@echo "AI Sandbox Unified Test Front Door (Issue #100)"
	@echo "  make test-go          Run Go portal unit tests with race detector"
	@echo "  make test-unit        Run Stage 1 offline Python unit & manifest tests (uv + pytest)"
	@echo "  make test-integration Run Stage 2 live integration tests (+ HTML/JUnit report)"
	@echo "  make test-security    Run Stage 2 live security tests (+ HTML/JUnit report)"
	@echo "  make lint             Run Go, Shell, and Python linters"

test-go:
	cd portal && go vet ./... && golangci-lint run && go test -race -v ./...

test-unit:
	uv run pytest -m unit

test-integration:
	mkdir -p $(REPORT_DIR)
	uv run pytest -m integration --html=$(REPORT_DIR)/integration.html --self-contained-html --junitxml=$(REPORT_DIR)/integration.xml

test-security:
	mkdir -p $(REPORT_DIR)
	uv run pytest -m security --html=$(REPORT_DIR)/security.html --self-contained-html --junitxml=$(REPORT_DIR)/security.xml

test-all-live:
	mkdir -p $(REPORT_DIR)
	uv run pytest -m "not unit and not destructive" --html=$(REPORT_DIR)/live.html --self-contained-html --junitxml=$(REPORT_DIR)/live.xml

lint-py:
	uv run ruff check tests/
	uv run pyright

lint-sh:
	bash -n scripts/*.sh

lint-go:
	cd portal && go vet ./... && golangci-lint run

lint: lint-py lint-sh lint-go
