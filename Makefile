.PHONY: help install run doctor test lint check backtest-demo docker-build docker-up docker-down docker-logs clean

PYTHON ?= python

help:
	@echo "make install        install runtime + dev dependencies"
	@echo "make run            start the server on SQUAWK_HOST:SQUAWK_PORT (default 127.0.0.1:8000)"
	@echo "make doctor         validate config and connectivity (add ARGS=--offline to skip network)"
	@echo "make test           run the test suite"
	@echo "make lint           ruff check"
	@echo "make check          lint + test (what CI runs)"
	@echo "make backtest-demo  run the backtester on the bundled SYNTHETIC sample data"
	@echo "make docker-build   build the image"
	@echo "make docker-up      start the app (WITH_OLLAMA=1 adds the bundled Ollama)"
	@echo "make docker-down    stop the stack"

install:
	$(PYTHON) -m pip install -r requirements-dev.txt

run:
	$(PYTHON) -m squawkbox run

doctor:
	$(PYTHON) -m squawkbox doctor $(ARGS)

test:
	$(PYTHON) -m pytest -q

lint:
	$(PYTHON) -m ruff check .

check: lint test

backtest-demo:
	$(PYTHON) -m backtest --headlines backtest/sample/headlines.jsonl --prices-source csv \
		--prices backtest/sample/prices --min-confidence 0.6 --out backtest_out

docker-build:
	docker compose build

docker-up:
ifeq ($(WITH_OLLAMA),1)
	docker compose --profile ollama up -d --build
else
	docker compose up -d --build
endif

docker-down:
	docker compose --profile ollama down

docker-logs:
	docker compose logs -f --tail=100

clean:
	$(PYTHON) -c "import shutil; [shutil.rmtree(p, ignore_errors=True) for p in ('.pytest_cache', '.ruff_cache', 'backtest_out')]"
