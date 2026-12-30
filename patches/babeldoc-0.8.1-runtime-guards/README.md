# Patched BabelDOC 0.8.1 Rust extension

`_rust_il.abi3.so.xz` is the `babeldoc-py-bridge` Rust extension built from the
BabelDOC 0.8.1 source distribution with `babeldoc-0.8.1-runtime-guards.patch`
applied.  The job image unpacks it over
`/app/.venv/lib/python3.12/site-packages/babeldoc/_rust_il.abi3.so`.

The patch fixes four parser/request bugs that corrupted stage captures or
dropped figure content before the Python runtime guards could see it:

1. `styles_and_formulas.rs`: `merge_formulas` used `calculate_iou_for_boxes`
   twice, but that helper returns intersection divided by the first box area
   (a one-way containment ratio), not IoU.  A small formula wholly inside a
   large wrapped formula was merged with it, scrambling character order.  The
   patch uses a symmetric intersection-over-union helper instead.
2. `styles_and_formulas.rs`: a template placeholder such as `{subject}` was
   split into separate brace formula slots and a translatable `subject` span.
   The patch keeps `{identifier}` together as one formula slot, so the model
   receives one `<bN>` marker and typesetting restores the literal token.
3. `py_bridge/src/translation/ordinary.rs`: `compose_input_text` only measured
   geometry between character parts; formula placeholders were plain text parts
   without coordinates, so whitespace between a number/URL and an adjacent
   formula placeholder could disappear (e.g. `1https://...`).  Placeholder text
   parts now carry the formula bounding box and participate in spacing.
4. `parser_core/src/lib.rs`: a leading `h` (closepath with no current point,
   emitted by PGF/TikZ figure streams) was kept as `PathOp::ClosePath`, so the
   path's first op was not `MoveTo` and the whole curve was silently dropped.
   The job image's `_rust_il` parser now ignores `h` while the path is empty,
   preserving figure vector labels that BabelDOC otherwise omitted (e.g. page 2
   of the WUXGLMKS paper lost 31 glyph-outline paths).

## Reproduce

Requires the BabelDOC 0.8.1 sdist (e.g. from PyPI), a Rust toolchain, and
Python headers matching the PyO3 build (`PYO3_PYTHON=/usr/bin/python3.13` on the
current build host):

```bash
tar -xzf babeldoc-0.8.1.tar.gz -C /tmp/babeldoc-build
cd /tmp/babeldoc-build/babeldoc-0.8.1
patch -p1 < /path/to/babeldoc-0.8.1-runtime-guards.patch
cd rust
PYO3_PYTHON=/usr/bin/python3.13 cargo build --release -p babeldoc-py-bridge
# produced: rust/target/release/lib_rust_il.so
xz -9 -c rust/target/release/lib_rust_il.so > _rust_il.abi3.so.xz
```

The extension is dynamically linked only against glibc/libm/libgcc_s, matching
the Debian 13 job image (`ldd` verified after load in the container).
