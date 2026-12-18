CONFIG ?= baseline
CONCURRENCY ?= 4
OUTPUT_DIR ?= results
MODEL_RUNTIME ?= host
COMPOSE = docker compose
ifeq ($(MODEL_RUNTIME),docker)
COMPOSE = docker compose -f compose.yaml -f compose.models.yaml
UP_MODELS = weights
endif
TEST_PROJECT ?= $(or $(shell sed -n 's/^COMPOSE_PROJECT_NAME=//p' .env 2>/dev/null | tail -n 1),nimbusdesk-hw3)-contract
TEST = docker compose -p $(TEST_PROJECT) -f compose.yaml -f compose.test.yaml

.PHONY: env models weights up health seed test eval dev load down

env:
	@python3 tools/env.py

models:
	@bash tools/local_models.sh up

weights:
	@bash tools/local_models.sh weights

up: env $(UP_MODELS)
	@$(COMPOSE) build agent
	@CONFIG=$(CONFIG) $(COMPOSE) up --no-build --wait --wait-timeout 150

health:
	@python3 tools/client.py health

seed:
	@$(COMPOSE) exec -T agent python -m nimbus.seed

test: env
	@$(TEST) build agent
	@$(TEST) up --no-build --wait --wait-timeout 100
	@$(TEST) exec -T agent python -m nimbus.seed
	@python3 -m unittest discover -s tests -p 'test_*.py' -q
	@$(TEST) exec -T agent python -m tests.reindex_check

eval:
	@python3 tools/evaluate.py quality --config $(CONFIG) --output-dir '$(OUTPUT_DIR)'

dev:
	@python3 tools/evaluate.py quality --config $(CONFIG) --output-dir '$(OUTPUT_DIR)' --dev

load:
	@python3 tools/evaluate.py load --config $(CONFIG) --output-dir '$(OUTPUT_DIR)' --concurrency $(CONCURRENCY)

down:
	@$(COMPOSE) down
