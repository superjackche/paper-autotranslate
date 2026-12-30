# Paper AutoTranslate

**面向 Zotero 的无人值守、自托管学术论文自动翻译流水线 —— 内置确定性科学保真 QA 门禁、自动 LLM 审校修复与 SHA-256 校验 WebDAV 回挂。**

**简体中文** | [English](README.md)

[![License: AGPL-3.0-only](https://img.shields.io/badge/License-AGPL%20v3-blue.svg)](LICENSE)

---

## 为什么做 Paper AutoTranslate？

目前开源社区已经有了优秀的底层排版引擎（`BabelDOC`、`PDFMathTranslate`）、单篇保真验证库（`PaperLocale`）和桌面触发式 Zotero 插件（`zotero-pdf2zh`）。**Paper AutoTranslate** 将它们整合成一套经数百篇真实论文实战打磨的 **7×24 小时无人值守后台流水线**：

1. **Zotero 全自动闭环**：论文入库 Zotero → 后台 PostgreSQL 持久化队列自动拉取并翻译（关掉笔记本电脑也能继续跑）→ 生成**纯中文**与**中英双语对照**两份 PDF → 经 SHA-256 校验上传 WebDAV 并自动回挂到 Zotero 条目下；插件支持自动预取近期译文。
2. **确定性科学保真 QA + 自愈审校回路**：通过版本化 Document IR 台账逐段核验公式、数字、单位、URL/DOI、参考文献保全、矢量图/图片完整性、CMap/Type 1 字体与模板占位符。被门禁拦截的段落自动进入可配置的 LLM 审校修复回路，避免静默产出损坏的 PDF。
3. **扫描件 OCR 与翻译彻底解耦**：原生文字页跳过 OCR；扫描页自动走可选的异步 `ocr-gateway`（`PaddleOCR-VL` / `PP-OCRv6`）生成受保护可搜索文字层后再排版翻译。
4. **原生支持任意 OpenAI 兼容接口**：支持 OpenAI、DeepSeek、Bilibili Index-Translate、Ollama、vLLM 等任意 `/v1/chat/completions` 接口，内置模型回退与别名路由。

---

## 系统架构

```mermaid
flowchart LR
    Z[Zotero 桌面端 + 插件] <-->|入队 / 状态 / 预取| API[paper-v5 API :8892]
    API <--> DB[(PostgreSQL 队列与 IR)]
    API -->|Dispatch Spool| W[Worker / Job Runner]
    W -->|待译段落| TR[Translator Bridge :8891]
    TR --> LLM1[任意 OpenAI 兼容大模型]
    W -->|QA 拦截段落| REV[可选审校修复 LLM]
    W -->|仅扫描页| OCR[可选 OCR 网关 :18197]
    W -->|排版与渲染| ENG[PaperLocale + BabelDOC]
    API -->|SHA-256 校验回挂| DAV[WebDAV + Zotero API]
```

---

## 快速开始（Docker Compose）

### 1. 克隆并填写配置

```bash
git clone https://github.com/superjackche/paper-autotranslate.git
cd paper-autotranslate
cp .env.example .env
```

编辑 `.env` 填入：
- `PAPER_AUTO_BACKEND_TOKEN`：Zotero 插件与后端通信的随机密钥。
- `ZOTERO_USER_ID`、`ZOTERO_API_KEY`、`WEBDAV_BASE_URL`、`WEBDAV_USERNAME`、`WEBDAV_PASSWORD`。
- `TRANSLATE_API_BASE`、`TRANSLATE_API_KEY`、`TRANSLATE_MODEL`（任意 OpenAI 兼容翻译模型）。
- `REVIEW_API_BASE`、`REVIEW_API_KEY`、`REVIEW_MODEL`（可选审校修复模型）。

### 2. 启动服务栈

```bash
docker compose up -d --build
```

> 首次构建镜像时，`scripts/fetch_fonts.py` 会自动按 `assets/fonts/provenance.json` 中的 SHA-256 拉取并校验开源中英文字体（约 88 MB）。

验证服务健康：

```bash
curl -fsS http://127.0.0.1:8892/healthz
```

### 3. 可选：启用扫描件 OCR 网关

```bash
cp deploy/compose/ocr-config.example.toml deploy/compose/ocr-config.toml
# 填入百度 AI Studio / PaddleOCR 令牌与调用方令牌
docker compose --profile ocr up -d --build
```

---

## Zotero 插件安装（Zotero 7+）

1. 前往 [GitHub Releases](https://github.com/superjackche/paper-autotranslate/releases) 下载预构建的 `Paper-AutoTranslate-0.3.3.xpi`（或本地运行 `python3 src/autotranslate/build.py build/Paper-AutoTranslate-0.3.3.xpi` 自行构建）。
2. 打开 Zotero：**工具 → 插件 → 从文件安装插件…** 选择该 `.xpi`。
3. 在插件设置中填写后端地址（如 `http://127.0.0.1:8892` 或你的 HTTPS 反向代理地址）以及 `PAPER_AUTO_BACKEND_TOKEN`。

---

## 进阶生产部署

如需单任务内存硬限制、Rootless **Podman + systemd Quadlet** 容器编排及异地 SFTP 备份恢复，请参见 [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) 与 [BUILD.md](BUILD.md)。

针对 BabelDOC 0.8.1 的 4 项可选 Rust 解析器修复补丁（对称公式 IoU、`{identifier}` 占位符保护、公式间距坐标、PGF/TikZ 起手空 `ClosePath`）已收录于 `patches/babeldoc-0.8.1-runtime-guards/`。

---

## 本地开发与离线测试

```bash
uv sync --locked --extra engine-a
uv run --frozen --extra engine-a pytest -q
```

全部 430+ 项单元与集成测试均使用合成 PDF 与本地回环模拟，完全离线可跑。

---

## 项目边界（Non-Goals）

- **本项目的定位**：自托管自动化翻译队列、Document IR 台账、科学保真 QA 门禁、审校修复编排层与 Zotero/WebDAV 闭环。
- **非目标**：本项目不替代底层 PDF 排版引擎本身；极端奇葩 LaTeX 宏包导致的底层排版或字形个案建议直接向 [BabelDOC](https://github.com/funstory-ai/BabelDOC) 或 [PaperLocale](https://github.com/hazugi2004/paperlocale) 反馈。

---

## 开源许可与致谢

本项目以 **GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)** 协议开源。详见 [LICENSE](LICENSE)、[THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md) 及 `vendor/paperlocale/0.8.20/V5-PATCHES.md`。
