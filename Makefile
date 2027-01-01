# Developer shortcuts. Requires uv (https://docs.astral.sh/uv/) and Node.js 22+.

.PHONY: setup core studio dev api check test docs docs-serve panel

setup:  ## Install core and Studio dependencies
	cd core && uv sync
	cd studio && npm install

core:  ## Run the core with the simulator, serving the built Studio
	cd studio && npm run build
	cd core && uv run picnicd --studio-dir ../studio/dist

dev:  ## Run the Studio dev server (start the core separately with: cd core && uv run picnicd)
	cd studio && npm run dev

api:  ## Regenerate the OpenAPI document and the Studio's TypeScript types
	cd core && uv run picnicd --print-openapi > ../docs/api/openapi.json
	cd studio && npm run gen:api

check:  ## Run every linter, type checker, and test suite (what CI runs)
	cd core && uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -n auto
	cd studio && npm run lint && npm run typecheck && npm test && npm run build

test: check

panel:  ## Build the control panel's firmware, in Espressif's ESP-IDF container (needs Docker)
	docker run --rm -v "$(CURDIR)/panel/firmware":/project -w /project espressif/idf:v6.0.2 \
		idf.py build

docs:  ## Build the website (picnicplace.org) into site/
	cd core && uv run --group docs zensical build --strict --clean -f ../zensical.toml

docs-serve:  ## Preview the website at http://localhost:8000
	cd core && uv run --group docs zensical serve -f ../zensical.toml
