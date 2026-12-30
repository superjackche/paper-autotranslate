from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

import pymupdf as fitz
from fontTools.ttLib import TTFont


@dataclass(frozen=True)
class FontFace:
    font: fitz.Font
    font_bytes: bytes
    name: str
    sha256: str
    role: 'source' | 'target'


_MONO = ('mono', 'courier', 'inconsolata', 'consolas', 'menlo', 'code')
_SCRIPT = ('script', 'hand', 'kai', 'klee', 'maruburi', 'comic')
_SANS = ('sans', 'arial', 'helvetica', 'calibri', 'lato', 'roboto', 'noto sans')
_SERIF = ('serif', 'times', 'roman', 'georgia', 'garamond', 'book')
# Only bundled, license-approved faces with verified U+2717 coverage.
_GLYPH_FALLBACKS = ('LXGWWenKai-Regular.1.520.ttf', 'LXGWWenKaiMonoTC-Regular.ttf')
# System DejaVu Sans faces supply rare Dingbat/Symbol glyphs (e.g. U+2724, U+2709)
# absent from bundled CJK/Noto faces while keeping installable embedding.
_SYSTEM_SYMBOL_FALLBACKS = (
    Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'),
    Path('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'),
)


def _cjk(char: str) -> bool:
    code = ord(char)
    return (0x2E80 <= code <= 0x9FFF or 0x3040 <= code <= 0x30FF
            or 0xAC00 <= code <= 0xD7AF or 0xF900 <= code <= 0xFAFF
            or 0xFF00 <= code <= 0xFFEF or 0x20000 <= code <= 0x323AF)


def _style(style: dict) -> tuple[bool, bool, bool, bool, bool]:
    name = str(style.get('source_font_name') or style.get('font') or '').lower()
    normalized = re.sub(r'^[a-z]{6}\+', '', name).replace(' ', '').replace('-', '')
    bold = bool(style.get('bold')) or 'bold' in normalized or 'black' in normalized
    italic = bool(style.get('italic')) or 'italic' in normalized or 'oblique' in normalized
    mono = bool(style.get('mono') or style.get('monospaced')) or any(x in normalized for x in _MONO)
    script = bool(style.get('script')) or any(x in normalized for x in _SCRIPT)
    serif = style.get('serif')
    if serif is None:
        serif = not any(x in normalized for x in _SANS) or any(x in normalized for x in _SERIF)
    return bold, italic, mono, bool(serif), script


def _embedding_allowed(data: bytes) -> bool:
    try:
        with TTFont(__import__('io').BytesIO(data)) as font:
            return not int(font['OS/2'].fsType) & 0x0302
    except Exception:
        return False


class FontPolicy:
    """Offline, deterministic source/target face selection."""

    def __init__(self, assets_root: Path, source_fonts: Iterable[FontFace] = ()):
        self.assets_root = Path(assets_root)
        self._faces: dict[tuple[str, bool, bool], FontFace] = {}
        self._source_fonts: dict[str, FontFace] = {}
        for face in source_fonts:
            self.register_source_font(face.name, face.font_bytes)
        if not self.assets_root.is_dir():
            raise FileNotFoundError(f'字体资产目录不存在：{self.assets_root}')

    @staticmethod
    def make_face(data: bytes, name: str, role: 'source' | 'target') -> FontFace:
        return FontFace(fitz.Font(fontbuffer=data), data, name,
                        hashlib.sha256(data).hexdigest(), role)

    def register_source_font(self, name: str, data: bytes) -> None:
        if data and _embedding_allowed(data):
            self._source_fonts.setdefault(hashlib.sha256(data).hexdigest(),
                                          self.make_face(data, name, 'source'))

    def _target(self, filename: str) -> FontFace:
        key = (filename, False, False)
        if key not in self._faces:
            path = self.assets_root / filename
            if not path.is_file():
                raise FileNotFoundError(f'缺少字体资产：{filename}')
            self._faces[key] = self.make_face(path.read_bytes(), path.name, 'target')
        return self._faces[key]

    def select(self, style: dict, char: str) -> FontFace:
        if len(char) != 1:
            raise ValueError('FontPolicy.select 每次只接受一个字符')
        bold, italic, mono, serif, script = _style(style)
        sha = style.get('source_font_sha256')
        if not _cjk(char) and sha in self._source_fonts:
            face = self._source_fonts[sha]
            if face.font.has_glyph(ord(char)):
                return face
        if mono:
            filename = 'LXGWWenKaiMonoTC-Regular.ttf'
        elif _cjk(char) and (italic or script):
            filename = 'LXGWWenKai-Regular.1.520.ttf'
        elif _cjk(char):
            filename = f'SourceHan{"Serif" if serif else "Sans"}CN-{"Bold" if bold else "Regular"}.ttf'
        else:
            family = 'Serif' if serif else 'Sans'
            suffix = 'Bold' if bold else 'Italic' if italic else 'Regular'
            filename = f'Noto{family}-{suffix}.ttf'
        face = self._target(filename)
        if not char.isspace() and not face.font.has_glyph(ord(char[0])):
            for fallback in _GLYPH_FALLBACKS:
                candidate = self._target(fallback)
                if candidate.font.has_glyph(ord(char[0])):
                    return candidate
            ordered_sys = (
                reversed(_SYSTEM_SYMBOL_FALLBACKS) if bold else _SYSTEM_SYMBOL_FALLBACKS
            )
            for sys_path in ordered_sys:
                if not sys_path.is_file():
                    continue
                sys_key = (str(sys_path), False, False)
                if sys_key not in self._faces:
                    data = sys_path.read_bytes()
                    if not _embedding_allowed(data):
                        continue
                    sys_face = self.make_face(data, sys_path.name, 'source')
                    self._faces[sys_key] = sys_face
                    self._source_fonts.setdefault(sys_face.sha256, sys_face)
                candidate = self._faces[sys_key]
                if candidate.font.has_glyph(ord(char[0])):
                    return candidate
            raise ValueError(f'字体 {filename} 缺少字形 U+{ord(char[0]):04X}')
        return face
