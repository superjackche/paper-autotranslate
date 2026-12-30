# Paper AutoTranslate

A Zotero 7–10 bootstrap plugin and a durable translation queue. Build and test instructions now live in the [project README](../../README.md).

`core.py` owns storage identity and the two-phase publication protocol. `worker.py` serializes discovery, immutable source snapshots and independent job-unit reconciliation. `run_job.py` invokes the existing OCR/translation pipeline with private per-job configuration. `service.py` exposes an authenticated queue API plus a non-secret update manifest. The root-owned launcher accepts only a task digest.

The coordinator admits independent documents within its configured slots and memory reserve. All documents share the bridge request budget. JSON-only clients use the SDK SSE collector, while existing SSE clients retain direct forwarding. Completed fallback or mixed-model translations can be redone with the preferred model after a confirmed recovery; new outputs are verified before the previous pair is trashed. The build's explicit deployment configuration supplies personal backend/update addresses; no private host is embedded in the generic package.
