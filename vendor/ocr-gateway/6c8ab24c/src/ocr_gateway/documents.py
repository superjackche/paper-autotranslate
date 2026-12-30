"""Inspect original files and construct page-preserving PDF parts."""

import os
import re
import shutil
import warnings
from dataclasses import dataclass
from hashlib import file_digest
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, UnidentifiedImageError

from .config import Settings
from .models import MEDIA_TYPES, Problem


@dataclass(frozen=True)
class PartFile:
    path: Path
    source_pages: tuple[int, ...]
    sha256: str


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def sync_directory(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)
    sync_directory(path.parent)


def require_space(directory: Path, amount: int, reserve: int) -> None:
    if shutil.disk_usage(directory).free < amount + reserve:
        raise Problem("storage_full", "OCR storage is below its configured free-space reserve", 507)


def canonical_ranges(value: str) -> str:
    if not value:
        return ""
    if not re.fullmatch(
        r"[1-9]\d{0,5}(?:-[1-9]\d{0,5})?(?:,[1-9]\d{0,5}(?:-[1-9]\d{0,5})?)*", value, re.ASCII
    ):
        raise Problem("invalid_page_ranges", "Use ascending 1-based ranges such as 2,4-6")
    spans: list[tuple[int, int]] = []
    for span in value.split(","):
        start, _, end = span.partition("-")
        first, last = int(start), int(end or start)
        if first > last or (spans and first <= spans[-1][1]):
            raise Problem("invalid_page_ranges", "Page ranges must be ordered and non-overlapping")
        if spans and first == spans[-1][1] + 1:
            spans[-1] = (spans[-1][0], last)
        else:
            spans.append((first, last))
    return ",".join(str(a) if a == b else f"{a}-{b}" for a, b in spans)


def selected_pages(ranges: str, total: int) -> tuple[int, ...]:
    if not ranges:
        return tuple(range(1, total + 1))
    pages: list[int] = []
    for span in ranges.split(","):
        start, _, end = span.partition("-")
        first, last = int(start), int(end or start)
        if last > total:
            raise Problem("invalid_page_ranges", "A requested page is outside the document")
        pages.extend(range(first, last + 1))
    return tuple(pages)


def prepare_parts(
    path: Path, media_type: str, ranges: str, page_limit: int, settings: Settings
) -> tuple[int, list[PartFile]]:
    if media_type != "application/pdf":
        if ranges not in {"", "1"}:
            raise Problem("invalid_page_ranges", "A single image has only page 1")
        if path.stat().st_size > settings.part_max_bytes:
            raise Problem("part_too_large", "The original image exceeds the upstream upload limit")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                with Image.open(path) as image:
                    if image.format != MEDIA_TYPES[media_type][1]:
                        raise Problem(
                            "input_type_mismatch", "Content-Type does not match the image"
                        )
                    if getattr(image, "n_frames", 1) != 1:
                        raise Problem("invalid_image", "Convert a multi-frame image to a PDF first")
                    image.verify()
        except (
            OSError,
            UnidentifiedImageError,
            SyntaxError,
            ValueError,
            Image.DecompressionBombWarning,
            Image.DecompressionBombError,
        ):
            raise Problem("invalid_image", "The supplied image could not be validated") from None
        return 1, [PartFile(path, (1,), sha256_file(path))]

    with path.open("rb") as stream:
        if b"%PDF-" not in stream.read(1024):
            raise Problem("input_type_mismatch", "Content-Type does not match a PDF file")
    try:
        with pdfium.PdfDocument(path) as pdf:
            total = len(pdf)
            if not 1 <= total <= settings.max_source_pages:
                raise Problem("input_page_limit", "The PDF page count is outside the service limit")
            pages = selected_pages(ranges, total)
            if (
                len(pages) == total
                and total <= page_limit
                and path.stat().st_size <= settings.part_max_bytes
            ):
                return total, [PartFile(path, pages, sha256_file(path))]

            parts: list[PartFile] = []

            def split(numbers: tuple[int, ...]) -> None:
                require_space(path.parent, settings.part_max_bytes, settings.min_free_bytes)
                target = path.with_name(f"pages-{numbers[0]:06d}-{numbers[-1]:06d}.pdf")
                staged = target.with_suffix(".pdf.tmp")
                try:
                    with pdfium.PdfDocument.new() as output:
                        output.import_pages(pdf, pages=[number - 1 for number in numbers])
                        with staged.open("wb") as stream:
                            output.save(stream)
                            stream.flush()
                            os.fsync(stream.fileno())
                    if staged.stat().st_size <= settings.part_max_bytes:
                        staged.replace(target)
                        sync_directory(target.parent)
                        parts.append(PartFile(target, numbers, sha256_file(target)))
                        return
                finally:
                    staged.unlink(missing_ok=True)
                if len(numbers) == 1:
                    raise Problem(
                        "part_too_large", "One PDF page exceeds the upstream upload limit"
                    )
                middle = len(numbers) // 2
                split(numbers[:middle])
                split(numbers[middle:])

            for offset in range(0, len(pages), page_limit):
                split(pages[offset : offset + page_limit])
            return total, parts
    except pdfium.PdfiumError:
        raise Problem(
            "invalid_pdf", "The PDF is invalid, unreadable, or password-protected"
        ) from None
