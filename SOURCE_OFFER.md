# Corresponding source offer

Paper AutoTranslate V5 is distributed under AGPL-3.0-only. The complete corresponding source for the deployed version, including PaperLocale 0.8.20, BabelDOC 0.8.1, the OCR Gateway, the Index bridge preimage and patches, build scripts, Quadlet units, dependency locks and font license texts, is available to network users from the authenticated `/api/v1/source` endpoint.

Complete corresponding source is publicly hosted at https://github.com/superjackche/paper-autotranslate and can also be downloaded from a running deployment's authenticated `/api/v1/source` endpoint (`paper-auto-v5-source.tar.gz`).

The archive manifest binds the deployment commit, image IDs/digests, build time and every included file's byte count and SHA-256. It contains no credentials, papers, queue database, runtime state, model cache or generated PDF. Font binaries and their licenses are included; the layout model and build-time asset cache are not.

To verify a downloaded archive, compare its SHA-256 with the response manifest and run:

```sh
tar -xzf paper-auto-v5-source.tar.gz
cd paper-auto-v5
uv sync --locked
uv run --frozen python tools/build_v5_images.py --check
uv run --frozen python tools/build_v5_images.py --source-offer-check
```

