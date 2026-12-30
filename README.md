# Paper AutoTranslate

**Unattended, self-hosted academic PDF translation pipeline for Zotero — with deterministic scientific QA gates, automatic LLM repair, and verified WebDAV publication.**

[简体中文](README.zh-CN.md) | **English**

[![License: AGPL-3.0-only](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)

---

## Why Paper AutoTranslate?

Existing tools solve individual pieces of academic PDF translation — layout engines (`BabelDOC`, `PDFMathTranslate`), single-file validators (`PaperLocale`), or desktop-triggered Zotero plugins (`zotero-pdf2zh`). **Paper AutoTranslate** connects them into a **24/7 background pipeline** battle-tested across hundreds of real research papers:

1. **Zero-Touch Zotero Loop**: Add a paper to Zotero → the background PostgreSQL queue picks it up even after you close your laptop → translates into both **Chinese-only** and **bilingual side-by-side** PDFs → uploads to WebDAV with SHA-256 verification and attaches them back to the Zotero item.
2. **Deterministic Scientific QA + Self-Healing Review**: Every translated segment is tracked in a versioned Document IR ledger and checked against strict scientific preservation rules (formulas, numbers, units, URLs/DOIs, bibliography preservation, vector/image counts, CMap/Type 1 fonts, template placeholders). Rejected segments are automatically routed to a configurable LLM reviewer/repair loop instead of silently producing broken PDFs.
3. **Decoupled Scanned-PDF OCR**: Native-text pages skip OCR completely. Scanned pages are routed through an optional asynchronous OCR gateway (`PaddleOCR-VL` / `PP-OCRv6`) that builds a protected searchable text layer before layout translation.
4. **Bring Your Own OpenAI-Compatible API**: Works with OpenAI, DeepSeek, Bilibili Index-Translate, Ollama, vLLM, or any OpenAI-compatible `/v1/chat/completions` endpoint, with automatic model fallback and alias routing.

---

## Architecture

```mermaid
flowchart LR
    Z[Zotero Desktop + Plugin] <-->|Enqueue / Status / Prefetch| API[paper-v5 API :8892]
    API <--> DB[(PostgreSQL Queue & IR)]
    API -->|Dispatch Spool| W[Worker / Job Runner]
    W -->|Text Segments| TR[Translator Bridge :8891]
    TR --> LLM1[Any OpenAI-Compatible LLM]
    W -->|QA Rejected Segments| REV[Optional Reviewer LLM]
    W -->|Scanned Pages Only| OCR[Optional OCR Gateway :18197]
    W -->|Layout & Render| ENG[PaperLocale + BabelDOC]
    API -->|SHA-256 Verified Upload| DAV[WebDAV + Zotero API]
```

---

## Quick Start (Docker Compose)

### 1. Clone and configure

```bash
git clone https://github.com/superjackche/paper-autotranslate.git
cd paper-autotranslate
cp .env.example .env
```

Edit `.env` and fill in:
- `PAPER_AUTO_BACKEND_TOKEN`: random shared secret for the Zotero plugin.
- `ZOTERO_USER_ID`, `ZOTERO_API_KEY`, `WEBDAV_BASE_URL`, `WEBDAV_USERNAME`, `WEBDAV_PASSWORD`.
- `TRANSLATE_API_BASE`, `TRANSLATE_API_KEY`, `TRANSLATE_MODEL` (any OpenAI-compatible endpoint).
- `REVIEW_API_BASE`, `REVIEW_API_KEY`, `REVIEW_MODEL` (optional reviewer/repair model).

### 2. Start the stack

```bash
docker compose up -d --build
```

> During the first image build, `scripts/fetch_fonts.py` automatically downloads and SHA-256 verifies the open-licensed CJK/Latin fonts listed in `assets/fonts/provenance.json` (~88 MB).

Verify health:

```bash
curl -fsS http://127.0.0.1:8892/healthz
```

### 3. Optional: Enable Scanned-PDF OCR

```bash
cp deploy/compose/ocr-config.example.toml deploy/compose/ocr-config.toml
# Fill in your PaddleOCR / AI Studio token & consumer token
docker compose --profile ocr up -d --build
```

---

## Zotero Plugin (Zotero 7+)

1. Download the pre-built `Paper-AutoTranslate-0.3.3.xpi` from [GitHub Releases](https://github.com/superjackche/paper-autotranslate/releases) (or build it yourself with `python3 src/autotranslate/build.py build/Paper-AutoTranslate-0.3.3.xpi`).
2. In Zotero: **Tools → Add-ons → Install Add-on From File…** and select the `.xpi`.
3. Open the Paper AutoTranslate panel and enter your backend URL (e.g. `http://127.0.0.1:8892` or your reverse-proxy HTTPS URL) and `PAPER_AUTO_BACKEND_TOKEN`.

Optional: enable automatic prefetching of newly translated PDFs in Zotero Config Editor (`extensions.zotero.paper-auto.prefetch.enabled = true`).

---

## Production Hardening & Advanced Deployment

For rootless **Podman + systemd Quadlet** production deployments (per-job memory-limited containers, isolated egress networks, SFTP backup/restore), see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) and [BUILD.md](BUILD.md).

Optional Rust parser patches for BabelDOC 0.8.1 (fixing symmetric formula IoU, `{identifier}` slots, placeholder spacing, and PGF/TikZ leading `ClosePath`) are included in `patches/babeldoc-0.8.1-runtime-guards/`.

---

## Local Development & Tests

```bash
uv sync --locked --extra engine-a
uv run --frozen --extra engine-a pytest -q
```

All 430+ unit and integration tests run offline using synthetic PDFs and loopback HTTP mocks.

---

## Scope & Non-Goals

- **Scope**: Self-hosted automation queue, Document IR ledger, deterministic scientific QA gates, LLM repair loop, Zotero/WebDAV verified publication, and desktop plugin.
- **Non-Goals**: This project is an orchestration and quality-assurance layer, not a replacement for upstream PDF layout engines. PDF-specific layout/font bugs in exotic LaTeX papers should generally be reported or upstreamed to [BabelDOC](https://github.com/funstory-ai/BabelDOC) or [PaperLocale](https://github.com/hazugi2004/paperlocale).

---

## License & Acknowledgments

Distributed under the **GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)**. See [LICENSE](LICENSE) and [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) for complete third-party attributions, vendored patches (`vendor/paperlocale/0.8.20/V5-PATCHES.md`), and open font licenses.
