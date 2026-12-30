"""Engine-independent contracts for translation and rendering."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Protocol

if TYPE_CHECKING:
    from .ir import CanonicalDocument


@dataclass(frozen=True)
class EngineContext:
    job_id: str
    source_sha256: str
    language_in: str = "en"
    language_out: str = "zh-CN"
    engine_version: str = ""
    font_policy: dict = field(default_factory=dict)
    ocr_models: list[str] = field(default_factory=list)
    engine_input_sha256: str = ""
    model_policy: str = "quality"
    translation_reviewer: (
        Callable[[list[dict], Callable[[dict, str], list[str]]], list[dict]] | None
    ) = None
    work_dir: Path = Path(".")

    def resolve(self, path: str | Path) -> Path:
        """Resolve artifact paths inside the job; input PDFs may be immutable siblings."""
        candidate = Path(path)
        if candidate.is_absolute():
            return candidate.resolve()
        if Path(path).resolve() == self.work_dir.resolve():
            return self.work_dir.resolve()
        from ..ir import resolve_artifact

        return resolve_artifact(self.work_dir, str(path))

@dataclass
class RenderedOutputs:
    mono: Path
    dual: Path | None = None
    document: CanonicalDocument | None = None
    qa_report: dict | None = None
    engine_evidence: dict = field(default_factory=dict)


class CheckpointWriter(Protocol):
    def write(self, stage: str, payload: dict) -> None: ...


class TranslationProvider(Protocol):
    def translate(self, segments, context): ...


class EngineAdapter(Protocol):
    name: str

    def run(self, source: Path, work_dir: Path, context: EngineContext,
            provider: TranslationProvider, checkpoint: CheckpointWriter) -> RenderedOutputs: ...

    def extract_ir(self, work_dir: Path, rendered: RenderedOutputs) -> CanonicalDocument: ...
