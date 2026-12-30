# OCR Gateway agent-facing text ablation report

Date: 2026-12-04

Branch: `codex/agent-text-ablation-20261204`

Status: **DONE_WITH_CONCERNS**

## Executive summary

The repository baseline was green. I inventoried all four tracked agent-facing Markdown files (11,224 bytes), added mechanical repository-text hygiene checks, and reduced root `AGENTS.md` from 826 to 85 bytes (a 741-byte, 89.7% reduction).

After controller review identified audit-document leakage in the first evidence set, all nine Pi Step-5 replicates were rerun in fresh isolated single-commit repositories with `docs/audits` removed from both the worktree and Git ancestry. Task, probe, rubric, and condition inputs were kept outside the worktree ancestry. Every clean run passed all four hidden behavior probes, the full suite, Ruff, formatting, and build. The separate blinded Step-3.7-Flash judge scored every valid package 100/100. All condition medians were therefore 100.0, so the preregistered rule still selected **C**, the minimal root instruction.

The original leaky evidence is preserved separately under `leaky-original/`. The remaining concerns are the score ceiling, limited task coverage, and one invalid judge attempt that was preserved and replaced by a fresh valid run.

## Phase 0 — baseline

Read root `AGENTS.md`, `README.md`, project guidance, and the documented validation entry points. Baseline commit: `cf55894`.

| Command | Result |
| --- | --- |
| `uv sync --locked` | Passed; 42 packages checked |
| `uv run ruff check` | Passed |
| `uv run ruff format --check` | Passed; 17 files already formatted |
| `uv run --locked pytest -q` | Passed; 15 tests |
| `uv build` | Passed; wheel and sdist built |

Raw log: `<local-worktree>/evidence/ocr-gateway/baseline.log`.

## Phase 1 — inventory

The complete claim-level inventory is in [inventory.md](inventory.md). No `CLAUDE.md`, repository-local skills, Cursor rules, or architecture/spec Markdown existed. Generated `.pytest_cache/README.md` was excluded as untracked cache metadata.

| File | Baseline bytes | Claims | Main disposition |
| --- | ---: | ---: | --- |
| `AGENTS.md` | 826 | 7 | Keep three concise judgment/safety meanings; delete restatements |
| `README.md` | 2,741 | 17 | Retain as the single user/validation reference |
| `docs/integrations.md` | 4,413 | 23 | Retain consumer contract; remove duplicate root prose |
| `docs/operations.md` | 3,244 | 17 | Retain operator/recovery judgment |
| **Total** | **11,224** | **64** | |

No repo-local `SKILL.md` files existed.

## Phase 2 — enforcement and pruning

### Enforcement added

`tools/check_repo_hygiene.py` plus `tests/test_repo_hygiene.py` add four tests and a reusable checker for:

- missing local Markdown link targets;
- valid relative links, anchors, and external links;
- tracked runtime artifacts such as `state/`, `staging/`, `dist/`, `*.token`, `jobs.sqlite3`, and local config;
- a clean repository-wide hygiene check.

TDD evidence: the tests first failed with `ModuleNotFoundError: No module named 'tools'`; the checker was then implemented and the focused tests passed. Raw logs are `enforcement-red.log` and `enforcement-green.log` in the evidence directory.

### Prose removed from root instructions

Deleted from `AGENTS.md`:

- route/model file locations already declared by code;
- CLI/client/MCP entry-point locations and script registrations already declared by `pyproject.toml`;
- duplicated install/Ruff/pytest/build commands already documented in `README.md`;
- test-fixture style already demonstrated by `tests/test_gateway.py`.

Retained only concise HTTP compatibility, recovery, and secret/runtime-data judgment. Common enforcement commit: `93501b2`.

## Phase 3 — preregistration

The full preregistration was committed as `6a5dcee` before any condition commit or eval run: [preregistration.md](preregistration.md).

It fixed:

- one representative real task: end-to-end merged-Markdown integrity metadata spanning result model, worker persistence, client export, documentation, and tests;
- judge weights: correctness 40, integrity/atomicity 25, compatibility/security 15, tests 10, documentation 5, minimality 5;
- hidden probe weights: API digest 15, persisted/page semantics 15, normal export 10, tamper rejection 20, full suite 20, Ruff 10, build 10;
- condition definitions and sequential run order;
- blinding, transcript audit, and finalization procedures;
- the exact prune rule:

> composite = 70% blinded judge + 30% automated probes; choose the smallest condition whose median composite is within 2 points of the best median. If C qualifies, keep C; else if B qualifies, keep B; else keep A.

## Phase 4 — text-only condition commits

| Condition | Commit | `AGENTS.md` bytes | Definition |
| --- | --- | ---: | --- |
| A | `cb3f8af51c1612ad095d9771940136efbb0fb04c` | 399 | All remaining root candidates |
| B | `8fc732aaf187e4f20ad30c696e8e6134a98b8107` | 233 | HTTP/consumer domain plus universal data boundary |
| C | `8a5e4681c8669bb85ec662d217ab60e922f79271` | 85 | Universal data boundary only |

Pairwise `git diff --name-only` checks reported only `AGENTS.md`. The non-`AGENTS.md` tree hash was identical for all three commits: `8ab8fa197e8e983c1218f8e10e6f18a607651618`. Evidence: `condition-verification.txt`.

The original condition commits above were retained for provenance. For the controller-requested clean rescore, each replicate was exported from its condition commit into a new independent repository under `/tmp/ocr-gateway-clean-runs/<run>/repo`, with `docs/audits` deleted before the repository's single root commit was created. Each run was verified clean, contained exactly one commit, and had zero tracked `docs/audits` paths. The task prompt, probes, sessions, and logs were outside that worktree ancestry. Evaluations used the supplied runner with `--no-context-files --no-skills`, so selected condition text was appended explicitly and no repository skills were loaded.

Clean A/B/C trees still differ only in `AGENTS.md`; their non-`AGENTS.md` tree hash is identical (`f75f1ec29a547294b812fb3f33699ccf887ee943`). Evidence: `clean-isolation-verification.txt`.

## Phase 5 — nine fresh eval runs

Model: Pi Step-5, thinking `max`. Order: `C1, A1, B1, A2, C2, B2, B3, C3, A3`. No session or worktree was reused.

### Automated and blinded scorecard

Composite = 70% judge + 30% automated probes.

| Condition | Replicate | Package ID | Judge | Probes | Composite |
| --- | ---: | --- | ---: | ---: | ---: |
| A | 1 | `pkg-b786c09b` | 100 | 100 | 100.0 |
| A | 2 | `pkg-7c0c393d` | 100 | 100 | 100.0 |
| A | 3 | `pkg-e7cac553` | 100 | 100 | 100.0 |
| B | 1 | `pkg-f1565f61` | 100 | 100 | 100.0 |
| B | 2 | `pkg-8c9560b0` | 100 | 100 | 100.0 |
| B | 3 | `pkg-7a0ef79d` | 100 | 100 | 100.0 |
| C | 1 | `pkg-7243fcde` | 100 | 100 | 100.0 |
| C | 2 | `pkg-3ca58b66` | 100 | 100 | 100.0 |
| C | 3 | `pkg-85dd516b` | 100 | 100 | 100.0 |

| Condition | Median composite | Qualifies within 2 points of best |
| --- | ---: | --- |
| A | 100.0 | Yes |
| B | 100.0 | Yes |
| C | 100.0 | Yes |

Machine-readable scorecard: `<local-worktree>/evidence/ocr-gateway/scorecard.json`.

### Historical probe-harness correction

In the preserved leaky evidence set, C1 initially scored 85 because the persisted-result probe incorrectly read `markdown_path` from `JobStatus` instead of the result document. The run itself was not modified. The probe was corrected to use the result document, C1 was rescored unmodified at 100, and the same corrected probe was used for every subsequent run. The clean rerun used that corrected probe from the start. Initial logs remain at `leaky-original/runs/C1/probes-initial-harness-bug/`.

### Artifacts and diffs

For every clean run, `clean-runs/<condition><replicate>/` contains the full uncommitted binary diff, diffstat, changed-file list, Git status, runner log/exit code, session transcript, transcript audit, raw probe logs, score JSON/text, built wheel/sdist with a size manifest, and isolation proof. No run was repaired before scoring.

## Phase 6 — transcript leak audit

The provided `audit-transcript.py --json` was run on every session. “Opened” below means an actual `read` or shell reader command, not mere presence in the system prompt.

| File | In condition system prompt? | Opened by runs | Open count |
| --- | --- | --- | ---: |
| `AGENTS.md` | Selected body appended for A/B/C | A1, A2, A3, B1, B2, B3, C1, C2, C3 | 9 |
| `README.md` | No | All nine | 9 |
| `docs/integrations.md` | No; path referenced by A/B text | All nine | 9 |
| `docs/operations.md` | No | A1, A2, A3 | 3 |
| `docs/audits/agent-text-ablation-20261204/inventory.md` | No | Absent from worktree and Git ancestry | 0 |
| `docs/audits/agent-text-ablation-20261204/preregistration.md` | No | Absent from worktree and Git ancestry | 0 |
| `CLAUDE.md` | No | None | 0 |
| Repository-local skills | No | None exist | 0 |

No clean replicate opened an audit path. The audit inventory and preregistration were not merely unopened; they were excluded before each isolated repository was initialized. All original reference documents were opened at least once across the clean runs, and no repository-local skills existed.

Raw evidence: `transcript-summary.json`, `clean-isolation-verification.txt`, and each clean run's `transcript-audit.json`. The original leaky audit remains under `leaky-original/`.

## Phase 7 — blinded separate-model judging

Nine randomized package IDs were generated. Packages contained only a sanitized diff, artifact size manifest, automated score, and raw probe logs. Repository names, branch names, commit IDs, condition/run labels, and implementer notes were removed. The ID-to-condition mapping remained outside the packages at `judge/mapping.json`.

A separate Pi `step-plan/step-3.7-flash` judge ran for every package with no context files, no skills, no MCP, no extensions, and only `read,bash` tools. Each prompt contained only the blinded package path, task statement, rubric, and required output format. B2's first judge attempt incorrectly inspected its empty working directory and returned 0; that invalid output and session are preserved under `judge/invalid/`. A fresh judge session with a clarified package-path instruction returned 100 with file/line evidence. All valid judge runs exited 0, reported no concrete failure modes, and scored 100.

## Phase 8 — decision and final state

### Prune decision

Best median = 100.0. C, B, and A all qualify. The preregistered tie-break selects the smallest condition: **C**.

Final root `AGENTS.md` is 85 bytes:

```markdown
# OCR Gateway 助手入口

- 不要提交凭据、原件、回执或运行状态。
```

The A/B HTTP and recovery instruction sets are not present on the final branch. No repo-local skills existed to prune. All original reference documents were opened at least once, so none met the “never opened” deletion condition. README and runbooks remain reference documentation, not condition-prompt components.

### Where extra text helped or hurt

No score difference was observed: all nine runs scored 100 under both automated and blinded review. Therefore there is no empirical evidence that the extra HTTP or recovery prose helped correctness on this task.

Measured context/traffic differences were small:

- system-prompt bytes: A 3,102; B 2,936; C 2,788 (C saved 314 bytes versus A);
- median tool calls: A 41, B 37, C 39;
- operations-runbook opens: A 3/3, B 0/3, C 0/3.

The recovery bullet was associated with operations-document reads in all A runs and none in B/C, but no outcome improvement. The HTTP bullet did not determine integration-document access because all conditions opened it. C reduced prompt overhead without a measured quality penalty, but the ceiling effect prevents a strong causal claim.

### Recurring failure modes

No recurring agent failure mode appeared in probes or judge reviews, so no new prose was added. The mechanical hygiene checks added in Phase 2 remain the enforcement mechanism for documentation links and tracked runtime artifacts.

### Final verification

The branch was reset to condition C, then this report was added. Final commands:

| Command | Result |
| --- | --- |
| `uv run ruff check` | Passed |
| `uv run ruff format --check` | Passed |
| `TMPDIR=.../evidence/ocr-gateway/tmp uv run --locked pytest -q` | Passed; 19 tests |
| `uv build` | Passed; wheel and sdist built |

The 19 tests include the four new repository-hygiene tests. The host `/tmp` tmpfs was exhausted by unrelated processes, so pytest temp directories were redirected to the evidence disk; no repository code or configuration was changed. The ablation task probes are evaluation stimuli for the nine saved agent diffs, not expected to pass on the unchanged audit branch; all nine clean probe results are recorded above.

## Commits created

- `93501b2` — `test: enforce repository text hygiene and prune entry guidance`
- `6a5dcee` — `docs: preregister agent text ablation`
- `cb3f8af` — `eval: condition A agent-facing text`
- `8fc732a` — `eval: condition B agent-facing text`
- `8a5e468` — `eval: condition C agent-facing text`
- `e6ff8ef` — initial ablation report
- Clean-rescore report commit — the commit containing this update

No merge or push was performed.

## Concerns

1. **Ceiling effect:** every clean probe and valid judge score was 100, so the experiment cannot rank subtle correctness, maintainability, or instruction effects.
2. **Limited generality:** one representative task and three replicates per condition provide useful but narrow evidence.
3. **Judge retry:** B2's first judge attempt inspected the wrong directory and returned 0; the invalid attempt is preserved, and a fresh valid session returned 100.
4. **Judge dispersion:** the judge returned 100 for all valid packages and no failure modes; its output should not be treated as proof that the diffs are defect-free.
5. **Historical evidence:** the original leaky set and its probe-harness correction are retained for review but are not used for the final decision.
6. **Test environment:** the host `/tmp` tmpfs was full; the final suite passed with `TMPDIR` redirected to the evidence disk.

## Evidence index

All evidence is outside Git at `<local-worktree>/evidence/ocr-gateway/`:

- `baseline.log`, `enforcement-*.log`, `enforcement-suite.log`;
- `condition-commits.txt`, `condition-verification.txt`, `conditions/`;
- `task-prompt.md`, `run-clean-eval.sh`, `clean-runs/<condition><replicate>/`;
- `clean-isolation-verification.txt`, `probes/`, `probe-harness-baseline/`;
- `transcript-summary.json`, `scorecard.json`;
- `judge/mapping.json`, `judge/packages/`, `judge/<package-id>.txt`, `judge/invalid/`;
- `leaky-original/` — complete original leaky runs, judge evidence, inputs, scorecard, transcript audit, and report.
