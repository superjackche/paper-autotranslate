# Agent-facing text inventory

Audit date: 2026-12-04. Baseline commit: `cf55894` (recorded here only; ablation packages are sanitized).

## Scope and method

The tracked agent-facing Markdown files were enumerated with `find`/`git ls-files`. There are no `CLAUDE.md`, repository-local skills, Cursor rules, or architecture/spec files in this repository. `.pytest_cache/README.md` is generated cache metadata and is not tracked or agent-facing.

Sizes are UTF-8 byte counts before this audit. Each row covers one claim or a tightly coupled claim group; together the rows cover every substantive statement in the four files.

Classes:

- **RESTATES** — code, types, tests, configuration, or another authoritative document already says it. Remove duplicate instruction prose; user/operator documentation may remain the single source of truth.
- **ENFORCEABLE** — a mechanical check can catch drift. Add the check first, then remove redundant instruction prose.
- **JUDGMENT** — context or a safety/recovery decision that automation cannot fully supply. Keep only if concise and useful.

## File summary

| File | Bytes | Claims | Purpose |
| --- | ---: | ---: | --- |
| `AGENTS.md` | 826 | 7 | Agent entry point |
| `README.md` | 2,741 | 17 | User quick start and API overview |
| `docs/integrations.md` | 4,413 | 23 | Consumer contract and integration guidance |
| `docs/operations.md` | 3,244 | 17 | Deployment, recovery, rotation, and backup runbook |
| **Total** | **11,224** | **64** | |

No repository-local `SKILL.md` files exist.

## `AGENTS.md` (826 bytes)

| ID | Lines | Claim | Class | Disposition |
| --- | --- | --- | --- | --- |
| A1 | 3 | Read `docs/integrations.md` before HTTP/response/consumer changes. | JUDGMENT | Keep concise; it identifies cross-surface compatibility judgment. |
| A2 | 3 | HTTP routes/models live in `server.py`/`models.py`. | RESTATES | Delete from root; imports and route declarations are authoritative. |
| A3 | 3 | The three commands enter through `cli.py`, `client.py`, and `agenttools.py`; scripts are registered in `pyproject.toml`. | RESTATES | Delete from root; entry points and script table are authoritative. |
| A4 | 4 | Read recovery and backup guidance before state/retry/persistence/deployment changes. | JUDGMENT | Keep concise; recovery intent is not fully inferable from types. |
| A5 | 4 | Production credentials, originals, receipts, and runtime state stay outside Git. | ENFORCEABLE + JUDGMENT | Add a tracked-runtime-artifact check for mechanical paths; retain the short secret/data invariant because content cannot be proven safe by a path check. |
| A6 | 5 | Install with `uv sync --locked`; run Ruff, pytest, and a local build. | RESTATES | Delete from root; `README.md` is the single validation reference. |
| A7 | 5 | Reuse synthetic PDF/PNG, temporary state, and mocked HTTP test patterns. | RESTATES | Delete from root; `tests/test_gateway.py` demonstrates the pattern. |

## `README.md` (2,741 bytes)

| ID | Line | Claim | Class | Disposition |
| --- | --- | --- | --- | --- |
| R1 | 3 | Private OCR service shared by OpenViking, AgentTeams, and Zotero; async Baidu AI Studio recognition. | JUDGMENT | Retain as concise product context. |
| R2 | 8 | Install locked dependencies. | RESTATES | Retain only in the user quick start; remove duplicate root prose. |
| R3 | 9 | Start the server with a TOML config. | RESTATES | Retain in quick start; CLI/config code is authoritative. |
| R4 | 10-11 | Set a consumer token file and parse a sample. | RESTATES | Retain in quick start; CLI flags/code are authoritative. |
| R5 | 14 | Use the example config; credentials are mode `0600`/`0400`. | ENFORCEABLE | Credential mode is enforced by `read_credential`; keep the user-facing pointer, not duplicate root prose. |
| R6 | 14 | Server listens on loopback; remote access uses private SSH or HTTPS and per-consumer tokens. | ENFORCEABLE + JUDGMENT | Transport/token rules are typed/tested; deployment choice remains operator guidance. |
| R7 | 14 | Deployment/recovery details are in the operations runbook. | JUDGMENT | Retain one link as the authoritative runbook pointer. |
| R8 | 20 | `POST /v1/jobs` accepts original bytes and returns 202. | RESTATES | Route/code/OpenAPI are authoritative; retain the user route table. |
| R9 | 21 | Status returns source digest, page counts, and callback state. | RESTATES | Retain route summary; `JobStatus` is authoritative. |
| R10 | 22 | Result returns original page numbers, Markdown, structured data, and assets. | RESTATES | Retain route summary; `Result` is authoritative. |
| R11 | 23-24 | Markdown and asset download routes exist. | RESTATES | Retain route summary; routes are authoritative. |
| R12 | 26 | Bearer auth, idempotency, selected pages, modes/models, and signed notification behavior. | RESTATES | Retain concise overview; models/server/integration docs are authoritative. |
| R13 | 26 | OpenAPI and integration manual contain complete fields. | JUDGMENT | Retain as the canonical documentation pointer. |
| R14 | 28 | PDFs may be uploaded unchanged or split page-preservingly; images are unchanged; fidelity and merge semantics. | RESTATES + JUDGMENT | Mechanics are code/tests; retain the short fidelity caveat because recognition quality is not a code guarantee. |
| R15 | 30 | Official upstream references. | JUDGMENT | Retain provenance links. |
| R16 | 35-39 | Locked install, Ruff, format check, pytest, and build commands. | ENFORCEABLE | Keep as the single validation entry point; CI/tests execute the checks. |
| R17 | 42 | Tests use synthetic documents/mock upstream; production data stays outside the repo. | RESTATES + JUDGMENT | Test style is visible in tests; retain the short production-data boundary. |

## `docs/integrations.md` (4,413 bytes)

| ID | Line | Claim | Class | Disposition |
| --- | --- | --- | --- | --- |
| I1 | 3 | HTTP upload, Python `OCRClient`, OpenAPI for other languages, README for CLI. | RESTATES | Retain as consumer orientation; code/OpenAPI are authoritative. |
| I2 | 7 | Send known source SHA in `X-Content-SHA256`; server checks before upstream submission. | ENFORCEABLE | Existing checksum test enforces it; retain contract documentation. |
| I3 | 7 | Retries reuse bytes/options/key; changed content with reused key is 409; same content/options reuse a job. | ENFORCEABLE | Existing idempotency tests enforce it; retain contract documentation. |
| I4 | 9-17 | Example upload headers/body. | RESTATES | Retain one executable-style example; server parameters are authoritative. |
| I5 | 19 | Submission returns 202/Location; states progress queued/running to succeeded/failed. | RESTATES | `JobState`, routes, and tests are authoritative; retain consumer summary. |
| I6 | 19 | Source/page counters and per-part persistence semantics. | RESTATES | Store/worker/tests are authoritative; retain field semantics. |
| I7 | 19 | Terminal errors expose code/message; waiting can resume by job ID. | ENFORCEABLE | Models/client/tests enforce it; retain consumer summary. |
| I8 | 19 | Error envelope shape. | ENFORCEABLE | Exception handlers/tests enforce it; retain contract documentation. |
| I9 | 21 | Successful result fields and page ordering. | RESTATES | `Result`/`Page` are authoritative; retain contract documentation. |
| I10 | 21 | Structured payload preserves upstream fields; cross-model fields are outer fields. | JUDGMENT | Retain concise schema guidance. |
| I11 | 21 | Asset fields and verified image export with relative Markdown names. | ENFORCEABLE | Asset model/export checks enforce it; retain contract documentation. |
| I12 | 25 | Admin registers callback URL/HMAC key; notify requests signed terminal events after durable result. | ENFORCEABLE + JUDGMENT | Config/worker/tests enforce mechanics; retain operator setup judgment. |
| I13 | 25 | Event payload is limited to status/result path/classified error; receiver authenticates body reads. | ENFORCEABLE + JUDGMENT | `CallbackEvent` enforces shape; retain minimization/security rationale. |
| I14 | 27 | Signature is `v1=` HMAC-SHA256 over timestamp + `.` + raw body; helper verifies age/signature. | ENFORCEABLE | Client tests enforce it; retain wire contract. |
| I15 | 27 | Receivers deduplicate event IDs, persist before 2xx; retries reuse ID with fresh timestamp; delivery and OCR states differ. | JUDGMENT | Retain concise delivery semantics; receiver behavior is outside this repo. |
| I16 | 31 | OpenViking stage writes only verified Markdown/images and returns a receipt. | ENFORCEABLE | `stage_openviking` and its test enforce it; retain integration contract. |
| I17 | 31 | Verify source SHA; preserve Office-original/derived-PDF relationship and historical receipts. | JUDGMENT | Retain cross-system provenance guidance. |
| I18 | 31 | Gateway owns splitting/localization/page order; existing writer owns dedupe/index/readback. | JUDGMENT | Retain ownership boundary. |
| I19 | 35 | Zotero submits layout/text for known missing pages, aligns boxes, and fails explicitly without coordinates. | ENFORCEABLE + JUDGMENT | Alignment code/tests enforce mechanics; retain caller responsibility and failure policy. |
| I20 | 35,37 | CLI JSON interface; caller still writes the PDF text layer; queues/caches keep existing rules. | JUDGMENT | Retain integration boundary. |
| I21 | 41 | AgentTeams uses local stdio MCP with separate credentials/inbox/output and HTTP-equivalent behavior. | RESTATES + JUDGMENT | Adapter/code enforce mechanics; retain isolation guidance. |
| I22 | 43-48 | MCP startup command with extra and paths. | RESTATES | Retain user command; CLI/packaging are authoritative. |
| I23 | 50 | MCP tools restrict inbox paths and export by job ID through a shared workspace. | ENFORCEABLE | `file_in_inbox` and adapter code enforce it; retain tool summary. |

## `docs/operations.md` (3,244 bytes)

| ID | Line | Claim | Class | Disposition |
| --- | --- | --- | --- | --- |
| O1 | 5 | Run as an ordinary user on the preferred host; release dirs track verified commits and `current`. | JUDGMENT | Retain operator deployment policy. |
| O2 | 5 | Config/state live outside release dirs; install from `uv.lock`. | ENFORCEABLE + JUDGMENT | Hygiene check covers tracked state; retain deployment boundary. |
| O3 | 7 | Production install excludes dev; MCP clients install the extra separately. | RESTATES | Retain runbook command; packaging is authoritative. |
| O4 | 8 | Use example config with absolute paths; state dir mode 0700; distinct random consumer/Paddle/callback credentials. | ENFORCEABLE + JUDGMENT | Code enforces modes/distinctness; retain setup guidance. |
| O5 | 8 | systemd may inject 0440 credentials from its private directory. | ENFORCEABLE | `read_credential` test enforces it; retain runbook instruction. |
| O6 | 9 | Install user unit; one instance per state dir; loopback plus authenticated Tailnet/SSH. | ENFORCEABLE + JUDGMENT | Lock/listener/config enforce mechanics; retain deployment choice. |
| O7 | 10 | Smoke-test health, submit/terminal/result/assets/callback and consumer isolation. | JUDGMENT | Retain operational acceptance judgment. |
| O8 | 12 | `max_inflight`, queue-full 10010 backoff/retry, part limits, and upload-size margin. | RESTATES + JUDGMENT | Defaults/code/tests enforce mechanics; retain tuning rationale. |
| O9 | 16 | SQLite records requests, provider IDs, parts, and callbacks; restart resumes by IDs/batch IDs. | RESTATES | Store/worker are authoritative; retain recovery overview. |
| O10 | 16 | Unresolved submissions remain `submission_unknown` for investigation; explicit rejection differs from ambiguity to avoid duplicate billing. | JUDGMENT | Retain high-value recovery judgment. |
| O11 | 18 | Diagnose auth, malformed results, and storage errors with logs/status; preserve evidence. | JUDGMENT | Retain troubleshooting judgment. |
| O12 | 18 | Runtime retains inputs/JSONL/results/delivery state under controlled local maintenance. | JUDGMENT | Retain data-boundary policy. |
| O13 | 18 | Logs contain error codes/job IDs, not originals/auth headers/signed URLs. | JUDGMENT | Retain security/logging policy; add tests if a concrete logger regression appears. |
| O14 | 20 | Rotate consumer tokens without renaming; preserve Paddle account for old batches; overlap callback signing keys. | JUDGMENT | Retain rotation order and compatibility reasoning. |
| O15 | 24 | Snapshot DB/input/artifacts consistently, preferably while stopped; record old SHA/config; verify schema compatibility before rollback. | JUDGMENT | Retain backup/rollback procedure. |
| O16 | 24 | Schema uses `PRAGMA user_version`, currently 1. | RESTATES | Store schema is authoritative; retain operator-visible version note. |
| O17 | 24 | Validate isolated backups without live workers or outbox replay. | JUDGMENT | Retain safety-critical recovery judgment. |

## Candidate instruction text after enforcement

Only `AGENTS.md` is a root instruction candidate. No repository-local skills exist. The planned post-enforcement root text contains:

1. HTTP/consumer changes: consult the integration contract and preserve cross-surface behavior (A1, JUDGMENT).
2. State/retry/persistence/deployment changes: consult recovery and backup guidance; avoid duplicate recognition and preserve recoverability (A4/O10/O15, JUDGMENT).
3. Never commit credentials, originals, receipts, or runtime state (A5, JUDGMENT residue after mechanical path enforcement).

All other root claims are deleted as restatements or enforced mechanically. README and the two runbooks remain reference documentation rather than condition-prompt components.
