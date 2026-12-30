"""Document stages used by OpenViking and the Zotero translation worker."""

from dataclasses import dataclass
from hashlib import file_digest
from itertools import groupby
from pathlib import Path

from pydantic import JsonValue

from .client import OCRClient
from .models import JobStatus, Problem, Result


def require_success(client: OCRClient, job: JobStatus) -> JobStatus:
    if job.status not in {"succeeded", "failed"}:
        job = client.wait(job.job_id)
    if job.status == "failed":
        if job.error is None:
            raise Problem("ocr_failed", "The OCR job failed without an error code")
        raise Problem(job.error.code, job.error.message)
    return job


def stage_openviking(
    client: OCRClient, document: Path, document_sha256: str, directory: Path
) -> Result:
    """Produce a verified Markdown and image stage for the existing corpus writer."""
    job = client.submit(document, source_sha256=document_sha256)
    require_success(client, job)
    result = client.export(job.job_id, directory, include_manifest=False)
    if result.source.sha256 != document_sha256:
        raise ValueError("OCR stage digest does not match the approved source")
    expected = {"document.md"} | {asset.name for page in result.pages for asset in page.assets}
    if {path.name for path in directory.iterdir()} != expected:
        raise ValueError("The OpenViking stage contains unexpected files")
    return result


@dataclass(frozen=True)
class TranslationPage:
    number: int
    layout: dict[str, JsonValue]
    text: dict[str, JsonValue]
    markdown: str


def zotero_pages(client: OCRClient, pdf: Path, numbers: list[int]) -> list[TranslationPage]:
    """Return layout masks and line boxes in the same pixel coordinate system."""
    if not numbers:
        return []
    if numbers[0] < 1 or numbers != sorted(set(numbers)):
        raise ValueError("Zotero page numbers must be unique, ascending and 1-based")
    ranges = []
    for _, group in groupby(enumerate(numbers), lambda item: item[1] - item[0]):
        run = [number for _, number in group]
        ranges.append(str(run[0]) if len(run) == 1 else f"{run[0]}-{run[-1]}")
    selected = ",".join(ranges)
    with pdf.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
    layout = client.submit(pdf, mode="layout", pages=selected, assets=False, source_sha256=digest)
    text = client.submit(pdf, mode="text", pages=selected, source_sha256=digest)
    results = []
    for job in (layout, text):
        require_success(client, job)
        result = client.result(job.job_id)
        if result.source.sha256 != digest or [page.number for page in result.pages] != numbers:
            raise ValueError("Paddle results do not cover the selected Zotero pages")
        results.append(result.pages)

    output = []
    for regions, lines in zip(*results, strict=True):
        if not regions.width or not regions.height or not lines.width or not lines.height:
            raise ValueError("Paddle did not report the dimensions needed to align text")
        if not isinstance(regions.structured.get("parsing_res_list"), list):
            raise ValueError("Paddle did not return the layout masks required by Zotero")
        texts, boxes = lines.structured.get("rec_texts"), lines.structured.get("rec_boxes")
        if not isinstance(texts, list) or not isinstance(boxes, list) or len(texts) != len(boxes):
            raise ValueError("Paddle did not return one bounding box per text line")
        normalized = []
        for box in boxes:
            if (
                not isinstance(box, list)
                or len(box) != 4
                or any(type(coordinate) not in {int, float} for coordinate in box)
            ):
                raise ValueError("Paddle returned an invalid text line bounding box")
            x0, y0, x1, y1 = box
            if not (0 <= x0 < x1 <= lines.width and 0 <= y0 < y1 <= lines.height):
                raise ValueError("Paddle returned a text line outside the recognized page")
            normalized.append(
                [
                    x0 * regions.width / lines.width,
                    y0 * regions.height / lines.height,
                    x1 * regions.width / lines.width,
                    y1 * regions.height / lines.height,
                ]
            )
        layout_data = {**regions.structured, "width": regions.width, "height": regions.height}
        line_data = {**lines.structured, "rec_boxes": normalized}
        output.append(TranslationPage(regions.number, layout_data, line_data, regions.markdown))
    return output
