.PHONY: test lint build-plugin build-images verify-images render-quadlet install-quadlet status upgrade-deps backup restore

STATE_DIR ?= $(HOME)/.local/state/paper-auto-v5
OCR_STATE_DIR ?= $(HOME)/.local/state/ocr-gateway
DB_URL ?= postgresql+psycopg://paper-api@/paper_auto?host=$(STATE_DIR)/backup/socket

test:
	uv run pytest -q tests/unit tests/integration
	node --check src/autotranslate/plugin/bootstrap.js
	node --check src/autotranslate/plugin/queue.js
	node --check src/autotranslate/plugin/prefetch.js
	node --test src/autotranslate/test_prefetch.js
	uv run python -m unittest discover -s src/autotranslate -p test_build.py -v

lint:
	uv run ruff check src/paper_auto tools tests

build-plugin:
	mkdir -p build
	uv run python src/autotranslate/build.py build/Paper-AutoTranslate-0.2.0.xpi

build-images:
	uv run python tools/build_v5_images.py --build

verify-images:
	uv run python tools/build_v5_images.py --check
	uv run python tools/build_v5_images.py --verify

render-quadlet:
	uv run python tools/render_quadlet.py --state-dir "$(STATE_DIR)" --ocr-state-dir "$(OCR_STATE_DIR)"

install-quadlet:
	uv run python tools/render_quadlet.py --state-dir "$(STATE_DIR)" --ocr-state-dir "$(OCR_STATE_DIR)" --install

migrate-db:
	PAPER_AUTO_DATABASE_URL="$(DB_URL)" uv run alembic upgrade head

backup:
	uv run python tools/backup_v5.py --backup-root "$(STATE_DIR)/backup" --state-dir "$(STATE_DIR)" --postgres-socket-dir "$(STATE_DIR)/backup/socket" --database-url "$(DB_URL)" --require-quiesced

upgrade-deps:
	uv lock --upgrade
	uv sync --all-extras
	$(MAKE) test

status:
	@echo "=== User services ==="
	@systemctl --user list-units --all 'paper-*' 'zotero-*' 'ocr-*' --no-pager || true
	@echo "=== Containers ==="
	@podman ps --format "table {{.Names}}\t{{.Status}}\t{{.Image}}" | grep -E 'NAMES|zotero|paper' || true
	@echo "=== Disk ==="
	@df -h / /tmp
