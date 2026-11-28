.PHONY: help setup dev-up dev-down migrate test test-backend test-frontend lint build backup

help:
	@echo "AI Options Intelligence - Developer Commands"
	@echo "  make setup         Install backend (uv) and frontend (npm) dependencies"
	@echo "  make dev-up        Start local development Docker stack"
	@echo "  make dev-down      Stop Docker stack"
	@echo "  make migrate       Run Alembic database migrations"
	@echo "  make test-backend  Run Pytest backend suite"
	@echo "  make test-frontend Run Playwright frontend tests"
	@echo "  make lint          Run backend ruff/mypy and frontend tsc/lint"

setup:
	cd backend && uv sync --all-extras
	cd frontend && npm install

dev-up:
	docker compose -f docker-compose.yml -f infrastructure/docker/compose.dev.yml up -d --build

dev-down:
	docker compose -f docker-compose.yml -f infrastructure/docker/compose.dev.yml down

migrate:
	cd backend && uv run alembic upgrade head

test-backend:
	cd backend && uv run pytest -v

test-frontend:
	cd frontend && npx playwright test

lint:
	cd backend && uv run ruff check . && uv run mypy app
	cd frontend && npm run typecheck && npm run lint

build:
	docker compose build
