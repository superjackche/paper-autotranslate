# V5 patches to PaperLocale 0.8.19

Upstream: PaperLocale tag 0.8.19, commit `6aa087ccb0e0f2502828d6786dbb4718fbf7773d` (AGPL-3.0-only).

## `src/paperlocale/font_policy.py` (new)

- Adds offline `FontPolicy(assets_root)` and `FontFace(font, font_bytes, name, sha256, role)`.
- Maps CN serif/sans regular and bold to Source Han CN; mono to LXGW WenKai Mono TC; CJK italic/script to LXGW WenKai; Latin to Noto regular/bold/italic. Registered embeddable source font programs are reused for covered Latin glyphs after the V4-equivalent `fsType` restriction.
- Missing glyphs fall back deterministically to bundled LXGWWenKai faces with proven coverage (for example U+2717); unsupported characters still fail. No runtime download, character deletion or substitution.

## `src/paperlocale/font_geometry.py`

- Bind nonzero- and zero-width `gid=-1` ligature continuations only through unique raw leader right-edge, Unicode, baseline, glyph and font evidence; adjacent characters remain separate.
- Bind zero-advance combining marks to a unique same-Unicode, same-baseline, zero-advance trace within half an em, preserving the real trace origin and outline.
- Unknown or ambiguous glyph evidence still fails closed; no target-font substitution or rasterization.
- Type 1/PFA source-code evidence uses the renderer's actual PDF `/Encoding` and declared character range; the font program's built-in encoding is only a fallback when the PDF omits it. Character-code remapping remains byte-exact during replay.
- When multiple PDF codes share one Type 1 glyph, only the unique code whose declared advance matches the real character width is accepted; equal-width aliases remain ambiguous and fail closed.
- Per-reference font tagging recovers the actual simple Type1 resource from the drawing stream; ToUnicode evidence may disambiguate equal-width aliases only when it identifies exactly one source code.
- Type 1/PFA source-code evidence is cached only after the font matrix passes the existing uniform positive-scale checks; unsupported matrices cannot reuse partially populated glyph geometry.

## `src/paperlocale/source_layout.py`

- Narrow a native table only when exactly one same-page table/figure detection has confidence at least 0.8, lies strictly inside the native rectangle, and contains all text in populated native cells; missing, low-confidence, wrong-page, empty or competing evidence preserves the original rectangle.
- New plans reject a duplicate native-table protection box when a high-confidence figure already covers more than half its area and every word in the strip above the first real cell belongs to a qualified plain-text region extending above the native box. The visual figure and real cells remain protected; unrelated table labels or cell text keep the native box. Older plans replay without this guard.
- Paragraph-mode parts and frames retain `font_style` (source family, serif/sans, bold, italic, mono, script).
- Detector `table_footnote` maps internally to `caption` with `note_kind='table_note'`; figure/table captions retain `figure_note`/`table_note` metadata without adding canonical PaperLocale kinds.
- Printable adjacent native `Notes:`, `Footnotes:`, `Source:` and `Legend:` blocks outside and close to figure/table bounds are classified as captions before protected-region assembly. Figure/table interiors remain protected.
- `fit_unit`/`fit_paragraph` accept optional `font_policy`; legacy calls retain their original behavior.
- Script-geometry revision 12 joins split upright lowered subscripts (`in`, `out`, `int`) only when a neighboring bold/math base and reduced raised group prove the relationship. Only the proven script lines move; remaining prose stays in its original block. Revision 11 and older checkpoints replay unchanged.
- Symbol revision 11 invalidates plans affected by the Type 1 matrix/cache fix; older plans replay their recorded symbol revision.

## `src/paperlocale/paragraph_layout.py`

- Frame `font_style` is retained; mixed CJK/Latin tokens are split by selected face before measuring.
- Placements record font role/name/SHA; same-baseline runs merge only when face and bold match.
- Per-character face selection drives measurement, writing and readback.
- Whole-line ink bounds measure each token with its selected face; a Latin first token no longer makes mixed Chinese prose fail preflight.

## `src/paperlocale/safe_text.py`

- Explicit `nonpainting-text` regions whose every nonempty character is absent from actual painted text traces no longer block erasure of overlapping visible body text.
- Formula/vector regions, strokes and painted protected characters remain enforced; the same evidence governs fixed-character presence checks after erasure.
- Editable body-ink masks support per-glyph fallback when one character lacks font evidence, preserving proven negative-bearing ink without exempting unsupported pixels. Protected text masks remain all-or-nothing.

## `src/paperlocale/contracts.py`

- Uses the bundled offline SCOWL vocabulary for generic uppercase heading/list-label classification; ordinary body abbreviations and short scientific markers remain enforced.
- Does not apply English-heading dictionary exemptions to CJK prose containing acronyms; Python `isupper()` treats uncased CJK characters as uppercase-compatible.
- Reconciles exact Chinese cardinal/ordinal/date equivalents without weakening quantities, units, formulas, citations or data-field identifiers.

## `src/paperlocale/preserved_workflow.py`

- `run_preserved` accepts optional `font_policy` and `checkpoint_callback(stage, payload)`.
- Policy mode requires local font assets, does not download regular/bold fonts or supplement missing glyphs, subsets each selected face, writes each placement with its own resource, and reads back with the same face.
- Policy mode skips default-face subsetting entirely: the default face may lack glyphs supplied by a policy fallback, while every embedded policy subset is checked against its actual placements.
- Inline formula/citation anchors replay original source glyphs and are excluded from replaceable-font subset collection; they do not need a target font identity.
- Runtime layout obstacles reuse the erasure predicate to exclude `nonpainting-text` regions whose every glyph is absent from painted traces. Source plans, protected regions and fixed-ink verification are unchanged; painted glyphs and formula/vector obstacles remain enforced.
- Before rendering, paragraph mode removes only regions proven `nonpainting-text` from the runtime protected set. Their invisible rectangles no longer reject translated visible text underneath; the persisted plan, painted text, formulas and vectors remain unchanged and strictly verified.
- Protected-region and outside-body pixel checks use a configurable sub-pixel anti-aliasing tolerance (`PAPERLOCALE_PIXEL_TOLERANCE`, default `4` RGB channel units) to absorb invisible MuPDF float32 path rounding while still blocking any visible displacement or missing content; protected regions also mask planned editable writing rectangles so overlapping figure boxes do not reject planned editable titles.
- Paragraph mode passes `allow_reorder=True` to `anchor_errors` so natural Chinese word order can reorder `{vN}` markers while strictly enforcing exact 1:1 marker conservation (no dropped, duplicated, or invented markers).
- Preservation evidence adds `font_runs[]` with role, name, SHA, pages and placement count.
- Callback payloads (exceptions propagate):
  - `translate`: `{batch_id, input_sha256, output_sha256, segment_ids}` from the pipeline owner, after each successful atomic translation write.
  - `layout`: `{layout_plan_sha256, preflight_sha256, segment_ids}` after layout and source-erasure preflight.
  - `render`: `{translated_sha256, layout_plan_sha256}` after candidate PDF rename.
  - `preservation`: `{report_sha256, translated_sha256}` after preservation report write.
  - `qa`: `{report_sha256}` after real QA report creation (only when the QA function produced report evidence).
- Existing strict `default_font=False` missing-glyph failures remain intact.
