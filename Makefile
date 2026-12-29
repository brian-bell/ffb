TRACKER := npm --prefix tracker
SEASON ?= 2026
# Publish gate: a real draftable board is several hundred players, so anything
# near-empty means a source degraded rather than a smaller draft pool.
MIN_BOARD_PLAYERS ?= 100

.PHONY: help init check-app test-backend-e2e refresh export-board deploy-board deploy-app deploy-all require-deploy-config

help:
	@echo "make init          Install Python and tracker dependencies"
	@echo "make test-backend-e2e  Run the offline CLI-to-Worker backend journey"
	@echo "make refresh       In-season sync + publish for both leagues (ARGS=\"--sunday\", \"--week-roll\", \"--dry-run\")"
	@echo "make deploy-board  Export and publish the persisted board.json to production KV"
	@echo "make deploy-app    Validate and deploy the tracker application"
	@echo "make deploy-all    Deploy the application, then publish the board"

init:
	uv sync
	cd tracker && npm i

check-app:
	$(TRACKER) run typecheck
	$(TRACKER) test

test-backend-e2e:
	./tests/e2e/run_backend_e2e.sh

# In-season CLI refresh; see scripts/inseason-refresh.sh --help for ARGS.
# make cannot forward the script's exit 3 (Yahoo steps skipped for a stale
# bundle), so it counts as success; the trailing `next:` line is the signal.
refresh:
	./scripts/inseason-refresh.sh $(ARGS) || [ $$? -eq 3 ]

export-board:
	uv run ffb board export $(SEASON) --output-dir exports

require-deploy-config:
	@test -n "$$FFB_WRANGLER_CONFIG" && test -f "$$FFB_WRANGLER_CONFIG" && ! test "$$FFB_WRANGLER_CONFIG" -ef tracker/wrangler.jsonc || { echo 'Set FFB_WRANGLER_CONFIG to your private deployment config.' >&2; exit 1; }
	@node tracker/scripts/private-deploy-config.mjs

deploy-board: require-deploy-config export-board
	test -s exports/board.json
	uv run python -c "import json,sys; n=len(json.load(open('exports/board.json')).get('players') or []); sys.exit(0 if n >= $(MIN_BOARD_PLAYERS) else f'exports/board.json holds {n} player(s), under MIN_BOARD_PLAYERS=$(MIN_BOARD_PLAYERS); refusing to publish')"
	cd tracker && npx wrangler kv key put --config "$$FFB_WRANGLER_CONFIG" --binding BOARD board:current --path ../exports/board.json --remote --preview false

deploy-app: require-deploy-config check-app
	@cd tracker && { names=$$(npx wrangler secret list --config "$$FFB_WRANGLER_CONFIG" --format json 2>/dev/null) || { echo "Cannot read the target Worker’s secret names." >&2; exit 1; }; printf '%s' "$$names" | node scripts/private-deploy-config.mjs --check-secrets; }
	cd tracker && npx wrangler d1 migrations apply DB --config "$$FFB_WRANGLER_CONFIG" --remote
	$(TRACKER) run build:client
	cd tracker && npx wrangler deploy --config "$$FFB_WRANGLER_CONFIG"

deploy-all: deploy-app deploy-board
