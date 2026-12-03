.PHONY: help dev run config test fix

help:
	@echo "dev     - install all dependencies"
	@echo "run     - serve every MCP server at http://127.0.0.1:8080/mcp/<name>"
	@echo "config  - write configs/mcp_config.json and print claude mcp add commands"
	@echo "test    - run tests"
	@echo "fix     - format with black and ruff"

dev:
	uv sync --all-extras

run:
	uv run -m src.serve

config:
	uv run -m src.serve config

test:
	uv run pytest -q

fix:
	uv run black src tests
	uv run ruff check --fix src tests
