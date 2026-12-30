# Paper AutoTranslate

**基于开放标准的自托管学术论文自动翻译平台 —— 支持热文件夹、OPDS 1.2、通用 WebDAV、REST API / Webhook 与 CSL-JSON，内置确定性科学保真 QA 门禁，Zotero 作为可选一等公民适配器。**

**简体中文** | [English](README.md)

[![默认翻译引擎: bilibili/Index-Translate](https://img.shields.io/badge/%E9%BB%98%E8%AE%A4%E7%BF%BB%E8%AF%91%E5%BC%95%E6%93%8E-bilibili%2FIndex--Translate-FB7299?style=for-the-badge&logo=github)](https://github.com/bilibili/Index-Translate) [![License: AGPL-3.0-only](https://img.shields.io/badge/License-AGPL%20v3-blue.svg?style=for-the-badge)](LICENSE) [![CI](https://img.shields.io/github/actions/workflow/status/superjackche/paper-autotranslate/ci.yml?branch=main&style=for-the-badge&label=CI)](https://github.com/superjackche/paper-autotranslate/actions)

> [!TIP]
> **默认推荐翻译引擎：[bilibili/Index-Translate](https://github.com/bilibili/Index-Translate)**（`Index-Translate-35B-A3B`）—— 专为学术与长文本优化，提供**免费官方翻译 API**，开箱即用！非常感谢 B 站 Index-Translate 团队的开源与免费 API 支持，觉得翻译效果好的话欢迎给 [bilibili/Index-Translate](https://github.com/bilibili/Index-Translate) 点个 Star ⭐！（同时也完全支持任意 OpenAI 兼容接口自由切换。）

---

## 真实效果展示（无后期修图）

以下为本系统（**`PaperLocale 0.8.20` + `bilibili/Index-Translate-35B-A3B`**）对经典公开论文 *Attention Is All You Need*（[arXiv:1706.03762](https://arxiv.org/abs/1706.03762)，全文 15 页 / 96 个片段）真实端到端直出对比，最终 `qa_status: passed`（运行期间确定性 QA 门禁自动拦截并经审校回路修复了 1 处真实括号漏配对错误）：

| 经典架构图与行内数学公式保留（第 3 页） |
| :---: |
| ![Attention Is All You Need 第 3 页原文与译文对比](docs/assets/attention-p3-architecture.png) |

| 复杂三线表、科学计数法与引用保真（第 8 页） |
| :---: |
| ![Attention Is All You Need 第 8 页原文与译文对比](docs/assets/attention-p8-table.png) |

> **大规模实战验证**：已在 **287 篇跨学科真实学术论文（共 114,268 个翻译片段）** 上完成全量端到端发布与 SHA-256 校验，所有公式、数字、单位、参考文献与矢量图均经过确定性门禁把关。

---

## 为什么做 Paper AutoTranslate？

Paper AutoTranslate 将保版排版引擎（`PaperLocale 0.8.20` + `BabelDOC 0.8.1`）封装成一套经数百篇真实论文实战打磨的 **7×24 小时无人值守翻译服务**，**不绑定任何单一文献管理工具或阅读器**：

1. **全面开放标准接入（不锁死阅读器）**：
   - **热文件夹（Watch Folder：`inbox/` → `outbox/`）**：扔进任意 PDF 自动排队翻译，译完自动吐出纯中文版（`-zh.pdf`）、双语对照版（`-bilingual.pdf`）与 QA 报告（`-qa.json`）。
   - **OPDS 1.2 书目订阅（`/opds`）**：KOReader、Readest、Thorium、Calibre、KyBook、Panels 等主流阅读器原生订阅，直接按书目浏览、搜索与下载译文。
   - **通用 WebDAV（RFC 4918）**：无需 Zotero API，直接推送到任意标准 WebDAV 网盘，无缝同步至 iPad 文件、PDF Expert、MarginNote、GoodNotes、Obsidian、Nextcloud 或 rclone。
   - **REST API + HMAC 签名 Webhook + CSL-JSON**：支持 `POST /api/v1/documents` 直接上传 PDF、完成后推送签名回调，并提供标准 CSL-JSON 文献元数据（`/api/v1/jobs/{id}/csl.json`）。
   - **可选 Zotero 7+ 适配器**：如果你是 Zotero 用户，填入 Zotero 凭据并安装可选插件，即可继续享受自动入队、SHA-256 校验回挂与本地自动预取。
2. **确定性科学保真 QA + 自愈审校回路**：通过版本化 Document IR 台账逐段核验公式、数字、单位、URL/DOI、参考文献、矢量图/图片与字体；被拦截段落自动进入 LLM 审校修复回路。
3. **扫描件 OCR 与翻译解耦**：原生文字页跳过 OCR；扫描页自动走可选的异步 `ocr-gateway`（`PaddleOCR-VL` / `PP-OCRv6`）构建受保护可搜索文字层。

---

## 默认推荐翻译引擎：`bilibili/Index-Translate`

本项目默认配置并强烈推荐使用 Bilibili 开源的 **[bilibili/Index-Translate](https://github.com/bilibili/Index-Translate)**（默认模型 `Index-Translate-35B-A3B`，接口 `https://index-translate.bilibili.com/v1`）：

- 针对学术论文与技术文档深度优化，数百篇真实论文实战表现极佳；
- **官方免费翻译 API**，开箱即用，无需繁琐充值或配置即可上手体验；
- **完全兼容 OpenAI 规范**：随时可通过修改 `.env` 无缝切换到任意 OpenAI 兼容服务（DeepSeek、OpenAI、Ollama、vLLM 等）：

| 翻译后端 | `TRANSLATE_API_BASE` | `TRANSLATE_MODEL` |
| --- | --- | --- |
| **Bilibili Index-Translate（默认推荐）** | `https://index-translate.bilibili.com/v1` | `Index-Translate-35B-A3B` |
| **DeepSeek** | `https://api.deepseek.com/v1` | `deepseek-chat` |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-4o-mini` |
| **Ollama / vLLM（本地自部署）** | `http://host.docker.internal:11434/v1` | `qwen2.5:14b` / `hy-mt3-30b-a3b` |

---

## 系统架构

```mermaid
flowchart LR
    subgraph Clients["开放标准接入与可选适配器"]
        WF["热文件夹 (inbox/ -> outbox/)"]
        OPDS["OPDS 1.2 阅读器 (KOReader / Readest / Calibre)"]
        API_C["REST API / CLI / Webhook"]
        Z["可选：Zotero 7+ 插件"]
    end

    WF & OPDS & API_C & Z <--> API["paper-v5 API :8892"]
    API <--> DB[(PostgreSQL 队列与 IR)]
    API -->|Dispatch Spool| W["Worker / Job Runner"]
    W --> TR["Translator Bridge :8891"]
    TR -->|默认| IDX["bilibili/Index-Translate (或任意 OpenAI 接口)"]
    W -->|QA 拦截| REV["可选审校修复 LLM"]
    W -->|仅扫描页| OCR["可选 OCR 网关 :18197"]
    W -->|排版与渲染| ENG["PaperLocale 0.8.20 + BabelDOC 0.8.1"]
    API --> OUT["本地 Outbox / OPDS / 通用 WebDAV / 可选 Zotero"]
```

---

## 快速开始（Docker Compose — 无需 Zotero）

### 1. 克隆并填写配置

```bash
git clone https://github.com/superjackche/paper-autotranslate.git
cd paper-autotranslate
cp .env.example .env
```

`.env.example` 已默认指向 **bilibili/Index-Translate**，只需改好 `PAPER_AUTO_BACKEND_TOKEN` 和 `POSTGRES_PASSWORD` 即可立刻跑起来。

### 2. 启动服务栈

```bash
# 核心服务（API + Worker + Index-Translate 桥）
docker compose up -d --build

# 同时启用热文件夹监听（把 PDF 丢进 ./inbox，译文自动出现在 ./outbox）
docker compose --profile watch up -d --build
```

> 首次构建镜像时，`scripts/fetch_fonts.py` 会按 `assets/fonts/provenance.json` 自动下载并 SHA-256 校验开源中英文字体（约 88 MB）。

### 3. 翻译你的第一篇论文

- **方式 A — 热文件夹**：将 `paper.pdf` 复制到 `./inbox/`，译完自动在 `./outbox/` 生成 `paper-zh.pdf`、`paper-bilingual.pdf` 与 `paper-qa.json`。
- **方式 B — 直接 HTTP 上传**：
  ```bash
  curl -X POST "http://127.0.0.1:8892/api/v1/documents?title=MyPaper" \
    -H "Authorization: Bearer $PAPER_AUTO_BACKEND_TOKEN" \
    -H "Content-Type: application/pdf" \
    --data-binary @paper.pdf
  ```
- **方式 C — OPDS 1.2 阅读器订阅**：在 KOReader / Readest / Calibre 中添加书库地址 `http://<你的主机>:8892/opds`。
- **方式 D — 可选 Zotero 插件**：前往 [GitHub Releases](https://github.com/superjackche/paper-autotranslate/releases) 下载 `Paper-AutoTranslate-0.3.3.xpi` 安装，并在 `.env` 中填入 Zotero 与 WebDAV 凭据。

### 4. 可选：启用扫描件 OCR 网关

```bash
cp deploy/compose/ocr-config.example.toml deploy/compose/ocr-config.toml
docker compose --profile ocr up -d --build
```

---

## 进阶生产部署与低耦合拆分

如需 Rootless **Podman + systemd Quadlet** 部署，或将个人凭据/备份与本开源上游解耦管理，请参见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) 与 [BUILD.md](BUILD.md)。

针对 BabelDOC 0.8.1 的 4 项可选 Rust 解析器修复补丁收录于 `patches/babeldoc-0.8.1-runtime-guards/`。

---

## 本地开发与测试

```bash
uv sync --locked --extra engine-a
uv run --frozen python scripts/fetch_fonts.py
uv run --frozen --extra engine-a pytest -q
```

---

## 项目边界（Non-Goals）

- **定位**：自托管自动化翻译队列、开放标准接入与分发（热文件夹、OPDS 1.2、通用 WebDAV、REST/Webhook/CSL-JSON）、Document IR 台账、科学保真 QA 门禁与可选 Zotero 适配。
- **非目标**：不替代底层 PDF 排版引擎本身；极端奇葩 LaTeX 宏包导致的底层排版或字形个案建议直接向 [BabelDOC](https://github.com/funstory-ai/BabelDOC) 或 [PaperLocale](https://github.com/hazugi2004/paperlocale) 反馈。

---

## 开源许可与致谢

本项目以 **GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)** 协议开源。详见 [LICENSE](LICENSE)、[THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) 及 `vendor/paperlocale/0.8.20/V5-PATCHES.md`。

特别鸣谢 [bilibili/Index-Translate](https://github.com/bilibili/Index-Translate)、[BabelDOC](https://github.com/funstory-ai/BabelDOC) 与 [PaperLocale](https://github.com/hazugi2004/paperlocale)。
