# Paper AutoTranslate V5 regression

Regression inputs and detailed reports are private. Never commit PDFs, titles,
Zotero item keys, local paths, model transcripts or credentials. The Git-safe
`aggregate.json` contains only source SHA-256, category, timing, peak RSS, QA
status and acceptance-gate results.

## Corpus selection

Prepare a private candidate manifest outside the repository. It is either a JSON
list or an object with a `documents` (or `corpus`) list. Every entry requires:

```json
{"path": "/private/papers/example.pdf", "sha256": "<64 lowercase hex>", "category": "math"}
```

Optional `title`/`key` fields are ignored and never emitted. Categories and exact
quotas are:

| Category | Quota |
| --- | ---: |
| `ieee-dual-column` | 10 |
| `acm` | 5 |
| `arxiv-ai` | 10 |
| `math` | 10 |
| `complex-table-figure` | 5 |
| `scan-font-anomaly` | 10 |

```sh
uv run python tools/select_regression_corpus.py \
  --manifest /private/v4-history-candidates.json \
  --output /private/paper-auto-v5-corpus.json
```

The tool verifies each candidate PDF against its declared SHA and sorts within
each category by SHA-256. Private candidates are used before supplemental ones.
`--supplement /private/public-supplements.json` opts into same-category public
supplements when the private pool is short. Selection fails with an
`insufficient quota` error instead of returning fewer than 50 documents; do not
lower the quotas. The selected manifest is written atomically with mode `0600`.

## Execution

Synthetic smoke run (no cloud or production service):

```sh
uv run python tools/run_regression.py \
  --synthetic-only --output /private/regression-synthetic
```

Fixtures cover dual-column layout, mathematics, captions/notes, links, rotated
labels, unchanged text, no-fit and scan/font anomaly. They produce canonical IR,
mono/dual PDFs, QA and contact sheets deterministically. The synthetic timing
comparison is only a smoke signal, not a V4 performance claim.

Private corpus execution requires a private adapter and a V4 baseline:

```sh
uv run python tools/run_regression.py \
  --corpus /private/paper-auto-v5-corpus.json \
  --v4-baseline /private/regression-v4.json \
  --runner private_regression_adapter:run \
  --output /private/regression-50
```

The adapter is a Python `module:callable` importable from the execution
environment. It receives `(source_path, entry)` and returns:

```json
{"job_dir": "/private/jobs/<job>", "engine_seconds": 12.5,
 "peak_rss_bytes": 123456789, "recovery_ratio": 1.0}
```

The job directory must contain a completed canonical job (`source.pdf`,
`manifest.json`, `segments.jsonl`, `translations.jsonl`, upstream QA,
`outputs/zh.pdf` and `outputs/bilingual.pdf`). The tool verifies the selected
source SHA, runs the V5 quality gate, checks dual geometry/links and records:

- source SHA, category, engine versions and requested/actual models;
- OCR requested model and provider evidence/fallback;
- source/mono/dual pages, fonts, images, vectors and links;
- quantities, preserved exceptions and coverage;
- engine elapsed time and process peak RSS;
- restart-recovery ratio;
- `contact-sheets/all-72.png` for every page and
  `contact-sheets/detail-144.png` for formula/table/warning pages.

`private-report.json` contains detailed evidence and is private. `aggregate.json`
is the redacted, Git-suitable summary. A nonzero exit status means the acceptance
gates did not all pass.

The V4 baseline is a list of objects with `source_sha256` and `engine_seconds`
(or a `documents` object containing that list). Timing uses the per-document
V5/V4 median ratio, then the median across matched documents.

## Acceptance gates

Every gate is mandatory and missing evidence fails closed:

- eligible coverage 100% (`translated == eligible > 0`);
- quantities/units 100% (`matched == expected`);
- mono page count/geometry 100%;
- missing images 0 and unexpected vector loss 0;
- unexpected blank pages 0 and severe overlaps 0;
- unrecorded model degradation 0;
- source mutation 0;
- restart recovery 100% (`recovery_ratio == 1.0`);
- median engine time at most 120% of V4;
- peak RSS at most 4 GiB per document.

Dual geometry is measured separately: one dual page per source page, width 2x,
unchanged height/rotation, and verified source/translated link destinations.

Machine QA renders every page at 144 DPI. Human review uses all-page 72-DPI
contact sheets and 144-DPI detail sheets for formula/table/warning pages. Record
the human reviewer and per-page conclusions in the private report before canary;
the automated gates do not replace that review.
