# OCR Gateway 运维

## 部署

服务建议在联想上以普通用户运行。发布目录按已验证 Git commit 分开，`current` 指向当前版本。配置和持久状态路径放在版本目录之外。依赖以 `uv.lock` 安装。

1. 在发布目录运行 `uv sync --locked --no-dev`。AgentTeams 客户端单独安装 `mcp` extra。
2. 将 [配置示例](../deploy/config.example.toml) 放到 `~/.config/ocr-gateway/config.toml`，填写实际绝对路径。`state_dir` 保持 `0700`。用现有凭据交付机制存放 Paddle 令牌，每个消费者用独立随机令牌。回调单独用签名密钥。消费端可通过 systemd `LoadCredential=` 注入，支持 systemd 在该单元专有凭据目录中创建的 `0440` 文件。
3. 将 [单元模板](../deploy/ocr-gateway.service) 安装到 `~/.config/systemd/user/`，重载并启用。每个状态目录只运行一个实例。服务器固定监听 loopback，跨主机使用认证的 Tailnet HTTPS 或已有私网 SSH 转发。
4. 核对 `/healthz`，再用合成 PDF 和 PNG 逐项走受理、终态、结果、图片及回调。对实际接入方验一次回读和账号隔离。

`max_inflight` 控制同一 Paddle 账号的在途分片数。默认 2，Paddle 明确返回 `10010` 时全局退避，稍后用同一批次与字节重试。布局每份不超过 200 页。保守的 100 页文字识别默认值可由运维配置调整，上限 200。`part_max_bytes` 给 AI Studio 50 MB 本地上传限制保留余量。

## 重启、故障与轮换

`jobs.sqlite3` 记录请求、请求意图、Paddle Job ID、分片与回调。普通重启从已保存的 Job ID 查询。没有 Job ID 的未决提交通过原 `batchId` 查询，无法确定结果时保留 `submission_unknown` 与现场供人工核对。请在 AI Studio 查明该批的实际状态后处理。明确拒绝与未决响应使用不同恢复路径，避免重复识别和计费。

检查 `journalctl --user -u ocr-gateway` 和 `GET /v1/jobs/{id}`。`401` 检查调用方令牌。终态 `provider_auth_failed` 检查 Paddle 凭据。出现 `provider_page_count_mismatch`、`provider_page_order_mismatch` 或 `invalid_checkpoint`，保留原件与分片以便定位。`storage_full` 表示达到配置的磁盘水位。运行时保留原始输入、上游 JSONL、结果和投递状态，纳入本机受控状态维护。日志使用错误码和任务 ID，不输出原件、认证头或对象存储签名链接。

轮换调用方 token 时保持其 consumer 名字相同，替换凭据文件后重启服务，并更新该调用方。Paddle 凭据轮换优先保持同一账号，确保既有批次仍可查询。签名密钥轮换时，先让接收方同时校验新旧签名密钥，再切发出方并等待旧回调结束。

## 备份与回退

状态目录中的数据库、输入和产物需做同一次一致性快照。可短暂停实例，按运维侧已有快照流程保存整个状态目录。库结构通过 `PRAGMA user_version` 标记。目前是版本 1。部署新代码前记录旧 Git SHA 和配置副本。回退时确认旧代码支持现有库结构，切回 `current` 并重启。从隔离副本验证备份时避免启动连接真实 Paddle 的 worker，也避免重放 outbox。
