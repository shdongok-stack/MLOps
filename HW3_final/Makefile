CONFIG ?= baseline
export CONFIG
CONCURRENCY ?= 4

.PHONY: up health seed test eval load down

up: .env
	docker compose up -d --build

.env:
	cp .env.example .env

health:
	curl -fsS http://127.0.0.1:8010/health

seed:
	docker compose exec -T app python solution/core.py

test:
	docker compose exec -T app python -m unittest discover -s solution -v

eval:
	docker compose exec -T -e CONFIG=$(CONFIG) app python solution/experiment.py eval

load:
	docker compose exec -T app python solution/experiment.py load $(CONCURRENCY)

down:
	docker compose down
