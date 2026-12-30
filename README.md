# Paper AutoTranslate

**Self-hosted, unattended academic PDF translation platform — built on open standards (OPDS 1.2, Watch Folder, WebDAV, REST API, Webhook, CSL-JSON), with deterministic scientific QA gates and optional Zotero integration.**

[简体中文](README.zh-CN.md) | **English**

[![Default Engine: bilibili/Index-Translate](https://img.shields.io/badge/Translation%20Engine-bilibili%2FIndex--Translate-FB7299?style=for-the-badge&logo=github)](https://github.com/bilibili/Index-Translate) [![License: AGPL-3.0-only](https://img.shields.io/badge/License-AGPL%20v3-blue.svg?style=for-the-badge)](LICENSE) [![CI](https://img.shields.io/github/actions/workflow/status/superjackche/paper-autotranslate/ci.yml?branch=main&style=for-the-badge&label=CI)](https://github.com/superjackche/paper-autotranslate/actions)

> [!TIP]
> **Default Translation Engine: [bilibili/Index-Translate](https://github.com/bilibili/Index-Translate)** (`Index-Translate-35B-A3B`) — high-accuracy academic paper translation with a **free official API** out of the box! Big thanks to the Bilibili Index-Translate team; if you find the translation quality helpful, please consider starring [bilibili/Index-Translate](https://github.com/bilibili/Index-Translate). *(Any standard OpenAI-compatible API is also supported.)*

---

## Real-World Showcase

Unedited side-by-side output from **Paper AutoTranslate (`PaperLocale 0.8.20` + `bilibili/Index-Translate-35B-A3B`)** on the public paper *Attention Is All You Need* ([arXiv:1706.03762](https://arxiv.org/abs/1706.03762), 15 pages, 96 segments, `qa_status: passed` — including 1 mismatched parenthesis automatically caught and repaired by the QA + review loop):

| Architecture Figure & Inline Math (Page 3) |
| :---: |
| ![Attention Is All You Need Page 3 Comparison](docs/assets/attention-p3-architecture.png) |

| Scientific Results Table, Citations & Metrics (Page 8) |
| :---: |
| ![Attention Is All You Need Page 8 Comparison](docs/assets/attention-p8-table.png) |

> **Battle-tested at scale**: Validated end-to-end across **287 real multi-discipline research papers (114,268 segments)** with 100% SHA-256 verified output pairs and zero silent QA gate bypasses.

---

## Why Paper AutoTranslate?

Paper AutoTranslate turns layout-preserving engines (`PaperLocale 0.8.20` + `BabelDOC 0.8.1`) into a **24/7 background translation server** that works with **whatever reader or workflow you already love** — KOReader, Readest, Calibre, PDF Expert, MarginNote, Obsidian, NAS folders, custom scripts, or Zotero:

1. **Open-Standard Access (No Reader Lock-In)**:
   - **Watch Folder (`inbox/` → `outbox/`)**: Drop any PDF into a folder; translated Chinese (`-zh.pdf`), bilingual (`-bilingual.pdf`), and QA report (`-qa.json`) appear automatically.
   - **OPDS 1.2 Catalog (`/opds`)**: Subscribe from KOReader, Readest, Thorium, Calibre, KyBook, or Panels to browse, search, and download translated papers directly.
   - **Generic RFC 4918 WebDAV**: Push outputs to any WebDAV server (iPad Files, PDF Expert, MarginNote, GoodNotes, Obsidian, Nextcloud, rclone).
   - **REST API + HMAC Webhooks + CSL-JSON**: Upload PDFs via `POST /api/v1/documents`, receive signed completion webhooks, and export standard CSL-JSON citation metadata (`/api/v1/jobs/{id}/csl.json`).
   - **Optional Zotero 7+ Adapter**: Prefer Zotero? Install the optional plugin and fill in your Zotero/WebDAV credentials for automatic library syncing and local prefetch.
2. **Deterministic Scientific QA + Self-Healing Review**: Every translated segment is tracked in a versioned Document IR ledger and verified against strict preservation rules (formulas, numbers, units, URLs/DOIs, bibliography, vectors/images, fonts). Rejected segments automatically enter a configurable LLM review/repair loop.
3. **Decoupled Scanned-PDF OCR**: Native-text pages skip OCR completely. Scanned pages route through an optional asynchronous OCR gateway (`PaddleOCR-VL` / `PP-OCRv6`) to build a protected searchable text layer.

---

## Recommended Translation Engine: `bilibili/Index-Translate`

Paper AutoTranslate defaults to and strongly recommends **[bilibili/Index-Translate](https://github.com/bilibili/Index-Translate)** (`Index-Translate-35B-A3B` via `https://index-translate.bilibili.com/v1`):

- High-accuracy academic translation tailored for research papers (tested across hundreds of real papers).
- **Free official API** out of the box — zero API key setup required to get started.
- **Standard OpenAI-Compatible Interface**: You can switch to **any** OpenAI-compatible `/v1/chat/completions` provider at any time by editing `.env`:

| Provider | `TRANSLATE_API_BASE` | `TRANSLATE_MODEL` |
| --- | --- | --- |
| **Bilibili Index-Translate (Default & Recommended)** | `https://index-translate.bilibili.com/v1` | `Index-Translate-35B-A3B` |
| **DeepSeek** | `https://api.deepseek.com/v1` | `deepseek-chat` |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-4o-mini` |
| **Ollama / vLLM (Self-hosted)** | `http://host.docker.internal:11434/v1` | `qwen2.5:14b` / `hy-mt3-30b-a3b` |

---

## Architecture

```mermaid
flowchart LR
    subgraph Clients["Open-Standard Clients & Optional Adapters"]
        WF["Watch Folder (inbox/ -> outbox/)"]
        OPDS["OPDS 1.2 Readers (KOReader / Readest / Calibre)"]
        API_C["REST API / CLI / Webhooks"]
        Z["Optional: Zotero 7+ Plugin"]
    end

    WF & OPDS & API_C & Z <--> API["paper-v5 API :8892"]
    API <--> DB[(PostgreSQL Queue & IR)]
    API -->|Dispatch Spool| W["Worker / Job Runner"]
    W --> TR["Translator Bridge :8891"]
    TR -->|Default| IDX["bilibili/Index-Translate (or any OpenAI API)"]
    W -->|QA Rejected| REV["Optional Reviewer LLM"]
    W -->|Scanned Pages| OCR["Optional OCR Gateway :18197"]
    W -->|Layout & Render| ENG["PaperLocale 0.8.20 + BabelDOC 0.8.1"]
    API --> OUT["Local Outbox / OPDS / Generic WebDAV / Optional Zotero"]
```

---

## Quick Start (Docker Compose — Zero Zotero Required)

### 1. Clone and configure

```bash
git clone https://github.com/superjackche/paper-autotranslate.git
cd paper-autotranslate
cp .env.example .env
```

`.env.example` already defaults to **bilibili/Index-Translate** — you only need to set `PAPER_AUTO_BACKEND_TOKEN` and `POSTGRES_PASSWORD` to start translating immediately.

### 2. Start the server (with optional Watch Folder)

```bash
# Core API + Worker + Index-Translate bridge
docker compose up -d --build

# Or include the Watch Folder daemon (drop PDFs in ./inbox -> outputs in ./outbox)
docker compose --profile watch up -d --build
```

> On the first build, `scripts/fetch_fonts.py` automatically downloads and SHA-256 verifies the open-licensed CJK/Latin fonts listed in `assets/fonts/provenance.json` (~88 MB).

### 3. Translate your first paper

- **Option A — Watch Folder**: Drop `my-paper.pdf` into `./inbox/`. Translated `my-paper-zh.pdf`, `my-paper-bilingual.pdf`, and `my-paper-qa.json` will appear in `./outbox/`.
- **Option B — Direct HTTP API**:
  ```bash
  curl -X POST "http://127.0.0.1:8892/api/v1/documents?title=MyPaper" \
    -H "Authorization: Bearer $PAPER_AUTO_BACKEND_TOKEN" \
    -H "Content-Type: application/pdf" \
    --data-binary @my-paper.pdf
  ```
- **Option C — OPDS 1.2 Reader**: Point KOReader / Readest / Calibre to `http://<your-host>:8892/opds`.
- **Option D — Optional Zotero Plugin**: Download `Paper-AutoTranslate-0.3.3.xpi` from [GitHub Releases](https://github.com/superjackche/paper-autotranslate/releases), install via **Tools → Add-ons → Install Add-on From File…**, and configure your Zotero credentials in `.env`.

### 4. Optional: Enable Scanned-PDF OCR

```bash
cp deploy/compose/ocr-config.example.toml deploy/compose/ocr-config.toml
docker compose --profile ocr up -d --build
```

---

## Production Deployment & Local Ops Split

For rootless **Podman + systemd Quadlet** deployments (or keeping personal secrets/backups decoupled from this upstream repo), see [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) and [BUILD.md](BUILD.md).

Optional Rust parser patches for BabelDOC 0.8.1 are included in `patches/babeldoc-0.8.1-runtime-guards/`.

---

## Local Development & Tests

```bash
uv sync --locked --extra engine-a
uv run --frozen python scripts/fetch_fonts.py
uv run --frozen --extra engine-a pytest -q
```

---

## Scope & Non-Goals

- **Scope**: Self-hosted automation queue, open-standard ingestion/distribution (Watch Folder, OPDS 1.2, Generic WebDAV, REST/Webhook/CSL-JSON), Document IR ledger, deterministic scientific QA gates, LLM repair loop, and optional Zotero integration.
- **Non-Goals**: This project is an orchestration and quality-assurance platform, not a replacement for upstream PDF layout engines. Exotic LaTeX PDF layout bugs should be reported upstream to [BabelDOC](https://github.com/funstory-ai/BabelDOC) or [PaperLocale](https://github.com/hazugi2004/paperlocale).

---

## License & Acknowledgments

Distributed under **GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)**. See [LICENSE](LICENSE), [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md), and `vendor/paperlocale/0.8.20/V5-PATCHES.md`.

Special thanks to [bilibili/Index-Translate](https://github.com/bilibili/Index-Translate), [BabelDOC](https://github.com/funstory-ai/BabelDOC), and [PaperLocale](https://github.com/hazugi2004/paperlocale).
