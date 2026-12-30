# OCR Gateway

OpenViking、AgentTeams 与 Zotero 共用的私有 OCR 服务。提交原始 PDF 或图片，立即取得任务 ID，按状态取回逐页 JSON、合并 Markdown 和可离线使用的图片。识别由百度 AI Studio 官方异步 API 执行。

## 快速开始

```sh
uv sync --locked
uv run ocr-gateway --config /path/to/config.toml
export OCR_GATEWAY_TOKEN_FILE=/path/to/consumer.token
uv run ocr parse ./sample.pdf --output ./parsed
```

用 [配置示例](deploy/config.example.toml) 建立本机配置。凭据文件权限为 `0600` 或 `0400`。服务只监听 `127.0.0.1:18197`。不同主机可用现有私网 SSH 转发或私网 HTTPS 入口，同一调用方使用独立令牌。部署与恢复见 [运维手册](docs/operations.md)。

## 接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `POST` | `/v1/jobs` | 原文件为 HTTP 请求体，以 `202` 返回任务 |
| `GET` | `/v1/jobs/{job_id}` | 任务状态、原件摘要、页数及回调状态 |
| `GET` | `/v1/jobs/{job_id}/result` | 原始页号、Markdown、结构数据与本地图片清单 |
| `GET` | `/v1/jobs/{job_id}/markdown` | 按原页顺序合并的 Markdown |
| `GET` | `/v1/jobs/{job_id}/assets/{name}` | 已保存的图片原件 |

用 `Authorization: Bearer …` 鉴权。可选 `Idempotency-Key` 与同一调用方、文件和解析参数绑定。调用方即使丢失 `202` 回包，也可重试原请求取得同一任务 ID。`pages=2,4-6` 仅处理指定原页，并保留原页号。`mode=layout` 默认使用 PaddleOCR-VL-1.6，返回 Markdown、版面和图片。`mode=text` 使用 PP-OCRv6，返回文本行及几何信息。`notify=true` 请求向该调用方预登记的地址发出签名终态事件。完整字段见运行时 `/openapi.json` 与 [接入手册](docs/integrations.md)。

符合页数与体积限制的 PDF 按原字节上传。更大的 PDF 通过 PDFium 复制页对象，每份最多 200 页，并适应官方上传体积限制。所选页面以外的内容留在本地。图片按原字节上传。保真指本服务保留 PDF 页内容及图片原字节，识别质量由上游模型和输入决定。结果按照原页号合并，跨分片表格和段落各保留其识别结果。

官方接口依据见 [AI Studio 异步文档](https://ai.baidu.com/ai-doc/AISTUDIO/fml7mozw5) 与 [PaddleOCR 官方客户端接口](https://www.paddleocr.ai/latest/en/version3.x/inference_deployment/serving/paddleocr_official_api/python.html)。

## 开发

```sh
uv sync --locked
uv run ruff check
uv run ruff format --check
uv run pytest -q
uv build
```

测试使用合成文档与本机模拟上游，覆盖真实 HTTP 合约和任务恢复。生产凭据、档案、处理缓存与回执保存在仓库外。
