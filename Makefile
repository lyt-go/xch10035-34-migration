.PHONY: install backend frontend test scenario legacy-db

install:
	cd backend && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
	cd frontend && npm ci

backend:
	cd backend && ./run.sh

frontend:
	cd frontend && npm run dev

test:
	cd backend && .venv/bin/python -m pytest tests/ -q

legacy-db:
	python3 scripts/build_legacy_db.py

scenario:
	python3 scripts/build_legacy_db.py
	backend/.venv/bin/python scripts/run_s7_scenario.py
