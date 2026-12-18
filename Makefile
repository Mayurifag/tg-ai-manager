.PHONY: all up up-prod preview preview-stop down logs clean ci format workflow-lint

# Default target
all: up

# Start the full stack (App + Valkey) with live rebuilds
up:
	docker compose up --build

preview:
	docker compose -p tg-ai-manager-preview -f compose.preview.yml up --build

preview-stop:
	docker compose -p tg-ai-manager-preview -f compose.preview.yml down

# Run the production image from registry
# - Pulls latest image
# - Loopback-only port and persistent named volume for account data
up-prod:
	docker pull ghcr.io/mayurifag/tg-ai-manager:latest
	docker run --rm -it \
		-p 127.0.0.1:14123:8000 \
		--mount type=volume,src=tg_ai_manager_prod_data,dst=/app_data \
		--env-file .env \
		--name tg_ai_manager_prod \
		ghcr.io/mayurifag/tg-ai-manager:latest

# Stop all containers
down:
	docker compose down --remove-orphans

# View logs from docker containers
logs:
	docker compose logs -f

# Clean up artifacts (optional)
clean:
	rm -rf __pycache__

workflow-lint:
	go run actionlint.kjanat.dev/cmd/actionlint@v1.17.1 .github/workflows/*.yml

ci:
	uv run --no-sync ruff format --check
	uv run --no-sync ruff check
	node --version > /dev/null
	for file in static/js/*.js; do node --check "$$file" || exit $$?; done
	uv run --no-sync python -m unittest discover -s tests

format:
	uv run --no-sync ruff format
	uv run --no-sync ruff check --fix
