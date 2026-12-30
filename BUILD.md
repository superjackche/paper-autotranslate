# Paper AutoTranslate V5 — Build & Maintenance Guide

## Prerequisites

- Linux x86_64, Podman 5.4+ with Quadlet generator (rootless)
- Python 3.12 (`uv` manages the locked virtual environment automatically)
- Network access to PyPI, Debian, and Docker Hub for builds & upgrades

## Day-to-day Commands (`Makefile`)

```sh
# 1. Sync local environment (includes PaperLocale 0.8.19 + BabelDOC 0.8.1 Rust wheel)
uv sync --all-extras

# 2. Run all unit, integration, and Zotero plugin tests
make test

# 3. Lint V5 Python code
make lint

# 4. Build the 3 streamlined container images (app, index, ocr) and update deploy/quadlet/images.json
make build-images
make verify-images

# 5. Render (and optionally install) rootless Quadlet units
make render-quadlet
make install-quadlet

# 6. Build the Zotero 10 plugin (.xpi)
make build-plugin

# 7. Upgrade upstream dependencies cleanly
make upgrade-deps
```

## Streamlined Container Stack

Instead of 6+ separate offline-wheelhouse containers and a Rust build stage, V5 uses **3 clean local images** plus official **PostgreSQL 17**:

| Image | Containerfile | Role |
|---|---|---|
| `localhost/paper-auto-v5-app:latest` | `deploy/images/app.Containerfile` | FastAPI API, Job Workers (Engine A PaperLocale + Engine B BabelDOC 0.8.1 in-process fallback), and Backup/Restore CLI |
| `localhost/paper-auto-v5-index:latest` | `deploy/images/index.Containerfile` | Index-Translate OpenAI-compatible bridge (`:8891`) |
| `localhost/paper-auto-v5-ocr:latest` | `deploy/images/ocr.Containerfile` | PaddleOCR async gateway (`:18197`, mounts `$HOME/.local/state/ocr-gateway`) |
| `docker.io/library/postgres:17` | (official pinned digest) | PostgreSQL 17 state database |

- **BabelDOC 0.8.1** installs directly from its official prebuilt PyPI `abi3` Rust wheel (with `stage-capture` enabled by default). Upgrading BabelDOC is simply bumping `pyproject.toml` and running `uv lock --upgrade-package BabelDOC`.
- **PaperLocale 0.8.19** is kept cleanly trimmed under `vendor/paperlocale/0.8.19/` with all V5 patches documented in `vendor/paperlocale/0.8.19/V5-PATCHES.md`.
- The ONNX layout model and Chinese fonts are baked into `app` at build time (automatically seeded from `deploy/images/babeldoc-assets/` when present locally) so runtime workers need zero model/font downloads.

## Backup & Self-Contained Restore

```sh
# Create a verified quiesced backup bundle
make backup

# Restore a verified bundle into a scratch/target state directory (+ optional Postgres restore)
uv run python tools/restore_v5.py \
  --bundle /path/to/backup/<tag> \
  --target-state-dir /path/to/scratch-state \
  --postgres-socket-dir /path/to/scratch-pg/socket
```
