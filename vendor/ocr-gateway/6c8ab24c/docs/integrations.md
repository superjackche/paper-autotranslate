# 接入 OCR Gateway

服务通过 HTTP 接收原文件。Python 调用方可用 `ocr_gateway.client.OCRClient`，其他语言按 `/openapi.json` 调用。[README](../README.md) 有 CLI 命令和基本参数。

## 提交与结果

用入库清单已知的摘要作为 `X-Content-SHA256`。服务会在任何上游提交前检查原请求体。重试时沿用原件、参数和 `Idempotency-Key`。若重用了键但改变了内容，返回 `409 idempotency_conflict`。同一调用方的相同内容和参数也会复用原任务。

```text
POST /v1/jobs?mode=layout&pages=2,4-6&notify=true
Authorization: Bearer <consumer-token>
Content-Type: application/pdf
Idempotency-Key: source-147-v1
X-Content-SHA256: <64 lowercase hexadecimal characters>

<original PDF bytes>
```

提交返回 `202` 和 `Location`。状态由 `queued`、`running` 进入 `succeeded` 或 `failed`。`source.page_count` 是原文件页数，`pages_total` 是所选页数，`pages_done` 在每个分片持久化后更新。终态失败时读 `error.code` 与 `error.message`。客户端停止等待以后可以用同一 `job_id` 续查。接口拒绝形如 `{"error":{"code":"...","message":"..."}}`。

成功结果包含 `schema_version`、`job_id`、`mode`、`model`、`source`、按原页升序的 `pages` 和 `markdown_path`。每页含 `number`、`markdown`、`structured`、`width`、`height` 和 `assets`。`structured` 保留上游模型的结构字段，跨模型通用字段请使用外层。每个图片条目有 `name`、下载 `path`、`media_type`、`sha256` 和 `size_bytes`。`ocr fetch` 将 Markdown、JSON 和校验后的原图落盘，Markdown 中的图片使用相对文件名。

## 完成事件

回调 URL 和 HMAC 密钥文件由管理员按调用方在部署配置中登记。客户端在提交时传 `notify=true`。AI Studio 的异步任务通过官方状态接口查询，网关在本地持久化整个结果后再发 `ocr.job.succeeded`，失败时发 `ocr.job.failed`。事件只含任务状态、结果相对路径和已归类的错误。接收端通过本身已有的访问令牌读取正文。

验签原文为 `X-OCR-Timestamp + "." + raw_body`，`X-OCR-Signature` 是 `v1=` 加 HMAC-SHA256 十六进制。可直接使用 `verify_callback` 检查签名与时效。接收端按 `event_id` 去重，持久化处理后返回 `2xx`。重试使用同一 `event_id` 和新的签名时间戳。回调投递状态与 OCR 执行状态分别查询，回调最终失败时仍可 GET 结果。

## OpenViking

`ocr_gateway.integrations.stage_openviking(client, document, document_sha256, directory)` 在专用目录中只写 `document.md` 和已校验的图片，结构化回执由函数返回。用原来源 SHA 检查 PDF 或图片。Office 先沿用现有 LibreOffice 转出的完整 PDF，将派生 PDF 的 SHA 传入网关，并在上层保留 Office 原件 SHA 与派生关系。分片、图片本地化与页序由网关负责，现有 writer 继续负责去重、索引和严格回读。保留先前已有的 OCR 与入库回执。精确授权过的历史逐页任务应按原清单收尾。

## Zotero 翻译

`ocr_gateway.integrations.zotero_pages(client, pdf, numbers)` 接收已确定缺少文字层的 1-based 页号。函数先提交布局和文字行两种任务，再等待两份结果。用 `TranslationPage.layout`、`TranslationPage.text` 交给现有的公式保护与文字层写回函数。文字框用上游明确的图像宽高换算，无对应坐标时显式失败。翻译队列、Zotero 插件和历史可搜索 PDF 的缓存按原规则管理。

`ocr zotero-pages scan.pdf --pages 2,4,5` 提供同一接口的 JSON 输出，可在隔离的 Python 环境调用。接入方仍负责原 PDF 的文字层写回。

## AgentTeams

AgentTeams 使用官方 MCP Python SDK 的本地 stdio 适配器。给它独立的凭据文件、准许送 OCR 的入站目录和结果目录。应用端每次调用提交、查询或导出，进度和失败与 HTTP 接口一致。

```sh
uv sync --locked --extra mcp
uv run ocr-mcp --url https://private.example \
  --token-file /path/to/agentteams.token \
  --input-dir /path/to/ocr-inbox --output-dir /path/to/ocr-results
```

在 MCP 客户端用同一条命令启动。`submit_ocr` 只允许入站目录内的相对文件名。`ocr_status` 根据 Job ID 查状态，`fetch_ocr` 导出结果到该 Job ID 的目录。通过共享工作区读取产物。
