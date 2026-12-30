# Third-Party Licenses and Attributions

Paper AutoTranslate (`paper-auto-v5`) is licensed under the **GNU Affero General Public License v3.0 only (`AGPL-3.0-only`)**. See [LICENSE](LICENSE) for the full license text.

This repository vendors or depends on the following third-party open-source projects and fonts. All licenses are compatible with `AGPL-3.0-only` when distributed as a combined work under AGPL-3.0-only, with their respective copyright notices and license terms preserved.

## Vendored Source Components

| Component | Path | Upstream | Version / Commit | License | Modifications |
| --- | --- | --- | --- | --- | --- |
| **PaperLocale** | `vendor/paperlocale/0.8.20/` | https://github.com/hazugi2004/paperlocale | `v0.8.20` (`6aa087ccb0`) | `AGPL-3.0-only` ([LICENSE](vendor/paperlocale/0.8.20/LICENSE)) | Offline font policy, Type1/PFA glyph geometry & encoding disambiguation, caption/heading & quantity validation fixes; documented in `vendor/paperlocale/0.8.20/V5-PATCHES.md`. |
| **Index-Translate Bridge** | `vendor/index-translate/` | https://github.com/bilibili/Index-Translate | `92d9ef5721` (`inference/llm/call_api.py`) | `Apache-2.0` ([LICENSE.Apache-2.0](vendor/index-translate/LICENSE.Apache-2.0)) | HTTP/2 pooling, shared admission, model fallback and OpenAI-compatible alias routing (`patches/index-translate-model-fallback.patch`). |
| **OCR Gateway** | `vendor/ocr-gateway/6c8ab24c/` | Same author (`ocr-gateway`) | `6c8ab24c` | `AGPL-3.0-only` | Bundled asynchronous PaddleOCR gateway service. |

## Core Runtime Dependencies (Installed via PyPI / `uv.lock`)

| Dependency | Upstream | License |
| --- | --- | --- |
| **BabelDOC** (`0.8.1`) | https://github.com/funstory-ai/BabelDOC | `AGPL-3.0` |
| **PyMuPDF** (`1.28.2`) | https://github.com/pymupdf/PyMuPDF | `AGPL-3.0` |
| **FastAPI / Pydantic / Uvicorn / httpx / SQLAlchemy / Alembic / pypdf / fontTools / Pillow** | Respective upstream PyPI projects | Permissive (`MIT` / `BSD` / `Apache-2.0`) |

Optional Rust parser patches for BabelDOC 0.8.1 are provided in `patches/babeldoc-0.8.1-runtime-guards/` under `AGPL-3.0-only`.

## Bundled Fonts

Font binaries are distributed under their original open font licenses (not altered under reserved font names). License texts are preserved in `assets/fonts/licenses/` and `src/pdf_layout/assets/LICENSE.txt`:

| Font Family | Files | License |
| --- | --- | --- |
| **Source Han Sans CN / Source Han Serif CN** | `assets/fonts/SourceHan*.ttf` | `SIL OFL-1.1` ([OFL-1.1.txt](assets/fonts/licenses/OFL-1.1.txt)) |
| **Noto Sans / Noto Serif** | `assets/fonts/Noto*.ttf` | `SIL OFL-1.1` ([OFL-1.1.txt](assets/fonts/licenses/OFL-1.1.txt)) |
| **LXGW WenKai / LXGW WenKai Mono TC** | `assets/fonts/LXGWWenKai*.ttf` | `SIL OFL-1.1` ([LXGW-OFL.txt](assets/fonts/licenses/LXGW-OFL.txt)) |
| **DejaVu Sans Mono** (subset) | `src/pdf_layout/assets/` | `Bitstream Vera` / Public Domain ([LICENSE.txt](src/pdf_layout/assets/LICENSE.txt)) |
