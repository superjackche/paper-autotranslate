"""The AgentTeams stdio MCP adapter for a designated OCR inbox."""

import argparse
import os
from pathlib import Path

from .client import OCRClient
from .config import read_credential
from .models import JobStatus, Mode


def file_in_inbox(root: Path, filename: str) -> Path:
    path = Path(filename)
    if path.is_absolute():
        raise ValueError("Provide a path relative to the configured OCR inbox")
    path = (root / path).resolve(strict=True)
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError("The file is outside the configured OCR inbox")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:18197")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--input-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    from mcp.server import MCPServer

    os.umask(0o077)
    inbox = args.input_dir.resolve(strict=True)
    if not inbox.is_dir():
        parser.error("The OCR inbox must be a directory")
    output = args.output_dir.resolve()
    if inbox.is_relative_to(output) or output.is_relative_to(inbox):
        parser.error("Use separate OCR input and output directories")
    token = read_credential(args.token_file)
    mcp = MCPServer("ocr-gateway", log_level="WARNING")

    @mcp.tool()
    def submit_ocr(
        filename: str, mode: Mode = "layout", pages: str = "", idempotency_key: str | None = None
    ) -> JobStatus:
        """Send a file from the dedicated OCR inbox to the configured PaddleOCR service."""
        path = file_in_inbox(inbox, filename)
        with OCRClient(args.url, token) as client:
            return client.submit(path, mode=mode, pages=pages, idempotency_key=idempotency_key)

    @mcp.tool()
    def ocr_status(job_id: str) -> JobStatus:
        """Check the progress or final error of an OCR job."""
        with OCRClient(args.url, token) as client:
            return client.status(job_id)

    @mcp.tool()
    def fetch_ocr(job_id: str) -> dict[str, str | int]:
        """Save a completed job's Markdown, structured result, and verified images."""
        with OCRClient(args.url, token) as client:
            # status() validates the ID before using it as a directory name.
            status = client.status(job_id)
            if status.status != "succeeded":
                raise ValueError("The OCR job must succeed before it can be exported")
            directory = output / job_id
            result = client.export(job_id, directory)
        return {
            "job_id": job_id,
            "pages": len(result.pages),
            "markdown": str(directory / "document.md"),
            "result": str(directory / "result.json"),
        }

    mcp.run(transport="stdio")
