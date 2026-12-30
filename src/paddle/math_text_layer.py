"""Keep each inline LaTeX expression as one protected vector-font glyph."""
from functools import lru_cache
import hashlib
from io import BytesIO
import re

import fitz
from fontTools.fontBuilder import FontBuilder
from fontTools.pens.recordingPen import DecomposingRecordingPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.ttGlyphPen import TTGlyphPen
from fontTools.ttLib import TTFont
from matplotlib import rc_context
from matplotlib.font_manager import FontProperties
from matplotlib.mathtext import MathTextParser


@lru_cache(maxsize=128)
def math_font(expression):
    with rc_context({'mathtext.fontset': 'stix'}):
        parsed = MathTextParser('path').parse(expression, dpi=72, prop=FontProperties(size=1000))
    pen = TTGlyphPen(None)
    for source, points, codepoint, x, y in parsed.glyphs:
        with TTFont(source.fname) as original:
            glyphs = original.getGlyphSet()
            outline = DecomposingRecordingPen(glyphs)
            glyphs[original.getBestCmap()[codepoint]].draw(outline)
            scale = points / original['head'].unitsPerEm
            outline.replay(TransformPen(pen, (scale, 0, 0, scale, x, y)))
    for x, y, width, height in parsed.rects:
        pen.moveTo((x, y))
        pen.lineTo((x + width, y))
        pen.lineTo((x + width, y + height))
        pen.lineTo((x, y + height))
        pen.closePath()
    name = 'ZoteroMath' + hashlib.sha256(expression.encode()).hexdigest()[:12]
    builder = FontBuilder(1000, isTTF=True)
    builder.setupGlyphOrder(['.notdef', 'formula'])
    builder.setupCharacterMap({0xE000: 'formula'})
    builder.setupGlyf({'.notdef': TTGlyphPen(None).glyph(), 'formula': pen.glyph()})
    builder.setupHorizontalMetrics({'.notdef': (0, 0), 'formula': (int(parsed.width), 0)})
    ascent, descent = int(parsed.height - parsed.depth), int(parsed.depth)
    builder.setupHorizontalHeader(ascent=ascent, descent=-descent)
    builder.setupNameTable({'familyName': name, 'styleName': 'Regular', 'psName': name})
    builder.setupOS2(sTypoAscender=ascent, sTypoDescender=-descent,
                     usWinAscent=ascent, usWinDescent=descent)
    builder.setupPost()
    buffer = BytesIO()
    builder.save(buffer)
    return fitz.Font(fontbuffer=buffer.getvalue()), ascent / 1000, descent / 1000


def add_math_text(page, rect, text):
    plain = fitz.Font('helv')
    tokens = [(('\ue000', *math_font(t)) if t.startswith('$') else (t, plain, 1, 0.25))
              for t in re.findall(r'\$[^$]+\$|[^\s$]+', text)]
    size = min(12, rect.height * 0.8)
    while size >= 0.5:
        rows, row, width = [], [], 0
        for word, font, ascent, descent in tokens:
            length = font.text_length(word, fontsize=size)
            if length > rect.width:
                break
            if row and width + length > rect.width:
                rows.append(row)
                row, width = [], 0
            row.append((word, font, ascent, descent, width))
            width += length + plain.text_length(' ', fontsize=size)
        else:
            rows.append(row)
            heights = [(max(t[2] for t in r) * size, max(t[3] for t in r) * size) for r in rows]
            if sum(a + d for a, d in heights) <= rect.height:
                break
        size *= 0.9
    else:
        raise ValueError('Math paragraph cannot fit its source rectangle')
    writer, baseline = fitz.TextWriter(page.rect), rect.y0
    for row, (ascent, descent) in zip(rows, heights, strict=True):
        baseline += ascent
        for word, font, _, _, offset in row:
            writer.append((rect.x0 + offset, baseline), word, font=font, fontsize=size)
        baseline += descent
    writer.write_text(page, render_mode=3)
    return len(text)
