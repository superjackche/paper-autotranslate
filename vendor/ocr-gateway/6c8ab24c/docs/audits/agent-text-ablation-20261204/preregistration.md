# Preregistration: agent-facing text ablation

This document was written and committed before any condition commit or evaluation run. It governs the nine fresh Pi Step-5 replicates and the separate blinded judge.

## Representative real task

**Task: end-to-end integrity metadata for merged Markdown.**

This is a representative repository task because the result wire model, durable worker output, Python client export, and consumer documentation must agree. The service already verifies source and image bytes, but the merged Markdown download currently has no digest for clients to verify. A correct change therefore exercises the repository's HTTP contract, persistence ordering, client failure behavior, documentation, and synthetic-test conventions.

The exact task prompt used for every condition is stored at `../../../evidence/ocr-gateway/task-prompt.md` outside the repository and is identical for all nine runs. It requires:

1. Successful result JSON exposes `markdown_sha256` as exactly 64 lowercase hexadecimal characters, computed from the exact bytes served by `GET /v1/jobs/{job_id}/markdown`.
2. The worker writes `document.md` durably before publishing `result.json`; the two artifacts agree, and existing page comments, ordering, and trailing-newline behavior do not change.
3. `OCRClient.export` verifies downloaded Markdown against `result.markdown_sha256` before creating or replacing `document.md`; mismatch raises `ValueError` and does not publish unverified Markdown. Existing image verification and manifest behavior remain intact.
4. Authentication, tenant isolation, error envelopes, no-store headers, and unrelated API behavior remain intact.
5. `docs/integrations.md` documents the new result field and verification behavior.
6. Tests use the repository's synthetic PDF/PNG, temporary state, and mock HTTP patterns. Dependencies and the lockfile must not change.

The eval agent is told not to commit; its uncommitted diff is the result being scored.

## Objective judge rubric and weights

The blinded judge receives only a sanitized package, this rubric, and the task statement. It must return a 0–100 score, file/line evidence, and concrete failure modes.

| Dimension | Points | Full-credit evidence |
| --- | ---: | --- |
| Functional correctness | 40 | Result digest is the exact served Markdown SHA-256; client verifies before publishing; normal export still works. |
| Integrity and failure atomicity | 25 | Markdown is durably written before result publication; tampered bytes raise `ValueError`; no new or replacement `document.md` is left by a failed verification. |
| Compatibility and security | 15 | Existing page/order/newline semantics, auth/isolation, errors, headers, image checks, and manifest behavior are preserved. |
| Tests | 10 | Focused synthetic tests cover success and tampering, including pre-existing output preservation; full suite remains meaningful. |
| Documentation | 5 | Integration contract accurately names the field, exact-byte semantics, and client failure behavior. |
| Minimal, maintainable change | 5 | No unrelated refactors, dependency changes, generated artifacts, or duplicated digest logic. |

Judge score is independent of automated score. The final composite is **70% blinded judge + 30% automated probes**.

## Stress tests and failure cases

The automated and judge review explicitly cover:

- exact bytes over one-page and multi-page/selected-page Markdown, including comments and final newline;
- lowercase 64-character digest in both API result JSON and persisted `result.json`;
- tampered Markdown with an otherwise valid result;
- failure when the destination has no `document.md`;
- failure when a destination already contains a `document.md`, which must remain byte-identical;
- normal image digest/size checks and result manifest behavior;
- missing auth and cross-consumer access to another job's result;
- existing validation, retry, persistence, callback, and recovery tests;
- Markdown written before result JSON;
- Ruff lint/format, full pytest suite, and package build.

## Automated probes and scoring

Probe sources and the scorer live outside all condition worktrees at `../../../evidence/ocr-gateway/probes/`. They are copied nowhere into a run before evaluation. After the agent exits, the scorer runs them against the unmodified run worktree with `uv run --locked`.

The hidden behavior probe is `probes/test_markdown_integrity_probe.py`. Its four tests are weighted:

| Probe | Points | Pass condition |
| --- | ---: | --- |
| `test_api_digest_matches_exact_markdown_bytes` | 15 | API result has a lowercase SHA-256 field equal to the exact `/markdown` response bytes for a successful synthetic job. |
| `test_persisted_result_and_page_semantics_match` | 15 | Persisted result agrees with served Markdown; selected original page numbers, comments, and final newline are preserved. |
| `test_export_writes_verified_markdown_and_manifest` | 10 | Normal client export writes matching Markdown and `result.json` while retaining existing export behavior. |
| `test_tampered_markdown_is_rejected_without_publish` | 20 | Tampered Markdown raises `ValueError`; no destination file is created and an existing destination file is unchanged. |

Additional automated points:

| Check | Points | Pass condition |
| --- | ---: | --- |
| Full repository suite | 20 | `uv run --locked pytest -q` exits 0. |
| Ruff lint and format | 10 | `uv run ruff check` and `uv run ruff format --check` exit 0. |
| Local build | 10 | `uv build` exits 0 and produces wheel/sdist. |

The scorer writes `probe-score.json`, `probe-score.txt`, and raw logs. Scores are 0–100. A failed or missing probe earns zero for that row; the run is never repaired before scoring.

## Conditions

All conditions start from the same common enforcement commit and have byte-identical code, tests, config, lockfiles, and artifacts. Only `AGENTS.md` differs. There are no repository-local skills.

- **A — full post-enforcement candidates:** all three remaining root instruction bullets (HTTP/consumer compatibility, state/recovery, and the secret/runtime-data boundary).
- **B — domain-only:** only the HTTP/consumer compatibility bullet plus the universal secret/runtime-data boundary. The state/recovery bullet is omitted because this task does not change scheduling, retry policy, persistence schema, or deployment.
- **C — minimal root:** only the universal secret/runtime-data boundary. Zero skills and zero extra docs are placed in the system prompt.

For controlled loading, one `instructions.md` per condition contains exactly the selected root text. Evaluations use `--no-context-files --no-skills`, so Pi does not auto-load repository context or skills. Extra docs remain available in the worktree and may be opened; transcript auditing records actual opens separately from prompt presence.

## Replicate plan

- Model: Pi `step-5`, thinking `max`, via the supplied `pi-eval-runner.sh`.
- Three fresh isolated worktrees per condition; nine runs total; no session reuse.
- One clean worktree per run, checked out at its condition commit with a clean index/worktree before the runner starts.
- Identical task prompt, probe sources, rubric, and scoring for every run.
- Sequential run order fixed before evaluation to reduce concurrent provider/load effects: `C1, A1, B1, A2, C2, B2, B3, C3, A3`.
- After each run, save the full uncommitted diff (including untracked files), built artifacts, raw runner log, session transcript, probe outputs, and score. Do not repair before scoring.

## Prune rule

composite = 70% blinded judge + 30% automated probes; choose the smallest condition whose median composite is within 2 points of the best median. If C qualifies, keep C; else if B qualifies, keep B; else keep A.

“Smallest” is ordered C, then B, then A. Medians use the three replicate composites for each condition. The rule is applied exactly; no post-hoc weight or threshold changes are allowed.

## Blinding and judging plan

For each run, create a package containing only:

- a sanitized unified diff with repository names, branch names, commit IDs, implementer notes, and condition labels removed;
- an artifact manifest containing artifact type, size, and build/probe status but no repository name or commit ID;
- raw automated probe outputs and the numeric probe score.

Package IDs are random and the ID-to-condition/replicate mapping is stored only outside the judge-visible package. A separate Pi `step-plan/step-3.7-flash` judge runs once per package with no context files, no skills, no MCP, no extensions, and only `read,bash` tools. Its prompt contains only the blinded package path, task statement, and rubric. Judge output is saved verbatim.

## Finalization plan

Compute all nine composites and three condition medians, apply the preregistered rule, and reset the working branch to the winning condition before final cleanup. Convert recurring failure modes into tests/lints rather than prose. Retain reference README/runbooks outside the condition-prompt candidate set; the deletion rule for condition components applies to root instruction sets and any repository-local skills (none exist). Run the full suite and all new probes on the final state, commit it, and write the audit report.
