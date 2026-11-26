PY ?= python

.PHONY: install lint test test-postgres eval eval-live eval-live-azure run demo smoke down

install:
	$(PY) -m pip install -r requirements-dev.txt

lint:
	ruff check .
	ruff format --check .
	$(PY) manage.py makemigrations --check --dry-run

test:
	$(PY) -m pytest

# Needs a PostgreSQL; `docker compose up -d db` provides one on :5432 if you publish the port.
test-postgres:
	DATABASE_URL=postgresql://invoice:invoice@localhost:5432/invoice_agent $(PY) -m pytest -rs

eval:
	$(PY) manage.py evaluate

# Calls the real model for every case. Costs money; needs ANTHROPIC_API_KEY.
eval-live:
	$(PY) manage.py evaluate --extractor claude

# The same cases through an Azure OpenAI deployment; needs the AZURE_OPENAI_* variables.
eval-live-azure:
	$(PY) manage.py evaluate --extractor azure_openai

run:
	$(PY) manage.py migrate
	$(PY) manage.py seed_demo
	$(PY) manage.py runserver

demo:
	docker compose up --build -d --wait
	@echo "API docs: http://localhost:8000/api/docs/"
	@echo "API key:  $$(docker compose exec -T web cat /tmp/demo-api-key)"

smoke:
	bash scripts/smoke.sh

down:
	docker compose down -v
