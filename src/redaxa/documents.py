"""Extraction, resumption, review coordinates and verified PDF publication."""

import asyncio
import hashlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    field_validator,
    model_validator,
)

from .policy import Entity, RedaxaError, decide

if TYPE_CHECKING:
    from .client import Redaxa


class Upload(BaseModel):
    document_id: UUID
    sha256: str


class Submitted(BaseModel):
    job_id: UUID
    document_id: UUID


class Batch(BaseModel):
    batch_id: UUID
    jobs: list[Submitted]


class Job(BaseModel):
    id: UUID
    document_id: UUID
    batch_id: UUID
    status: Literal["queued", "running", "failed", "succeeded"]
    error: str | None = None
    target_sha256: str | None = None
    artifacts: dict[str, str] = Field(default_factory=dict)


class BatchStatus(BaseModel):
    batch_id: UUID
    jobs: list[Job]


Coordinate = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]


class Region(BaseModel):
    """One explicitly approved rectangle in the processor's visible page frame."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    page: StrictInt = Field(ge=1, le=2000)
    bbox: tuple[Coordinate, Coordinate, Coordinate, Coordinate]

    @field_validator("bbox")
    @classmethod
    def _ordered(cls, box):
        x0, y0, x1, y1 = box
        if x0 >= x1 or y0 >= y1:
            raise ValueError("invalid_region")
        return box


class PublicationReview(BaseModel):
    """Portable approval data. The gateway derives tenant identity from credentials."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    schema_version: StrictInt = Field(default=1, ge=1, le=1)
    coordinates: Literal["pymupdf-unrotated-crop-points"] = "pymupdf-unrotated-crop-points"
    job_id: UUID
    searchable: StrictBool = False
    target_sha256: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False)
    regions: tuple[Region, ...] = Field(min_length=1, max_length=10_000, repr=False)


def _ordered_box(box):
    # PDF text can overhang the crop. Preserve it, unlike an approved Region.
    if box[0] >= box[2] or box[1] >= box[3]:
        raise ValueError("invalid_bbox")
    return box


def _nonempty(span):
    if span[0] >= span[1]:
        raise ValueError("invalid_range")
    return span


_Count = Annotated[StrictInt, Field(ge=0)]
_Point = Annotated[float, Field(strict=True, allow_inf_nan=False)]
_Size = Annotated[_Point, Field(gt=0)]
_Box = Annotated[tuple[_Point, _Point, _Point, _Point], AfterValidator(_ordered_box)]
_Span = Annotated[tuple[_Count, _Count], AfterValidator(_nonempty)]


class _Evidence(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)


class Anchor(_Evidence):
    range: _Span
    bbox: _Box
    precision: Literal["line", "word", "character"]
    source: Literal["pdf_text", "ocr"]
    confidence: Annotated[_Point, Field(ge=0, le=1)] | None = None
    estimated: StrictBool | None = None

    @model_validator(mode="after")
    def _character_span(self) -> Self:
        if self.precision == "character" and self.range[1] != self.range[0] + 1:
            raise ValueError("invalid_character_range")
        return self


class AnchorGap(_Evidence):
    range: _Span
    coverage: Literal["line_only", "missing"]
    reason: Literal[
        "no_word_geometry",
        "no_matching_word_candidate",
        "unusable_box",
        "outside_block",
        "unresolved_alignment",
    ]


class AnchorCoverage(_Evidence):
    words: _Count
    native: _Count
    ocr_only: _Count
    mixed: _Count
    line_only: _Count
    missing: _Count

    @model_validator(mode="after")
    def _total(self) -> Self:
        if self.words != self.native + self.ocr_only + self.mixed + self.line_only + self.missing:
            raise ValueError("invalid_anchor_coverage")
        return self


class OcrDiagnostics(_Evidence):
    line_text_count: _Count
    word_text_count: _Count
    word_box_count: _Count
    word_box_field_present: StrictBool
    matched_line_anchor_count: _Count
    matched_word_anchor_count: _Count


class Element(_Evidence):
    id: str | None = None
    type: str | None = None
    text_source: Literal["pdf_text", "ocr", "pp_structure"] | None = None
    precision: Literal["block"] | None = None
    bbox: _Box | None = None
    range: tuple[_Count, _Count]
    text: str = Field(repr=False)
    anchors: list[Anchor]
    anchor_gaps: list[AnchorGap] = Field(default_factory=list)

    @model_validator(mode="after")
    def _ranges(self) -> Self:
        start, end = self.range
        if end - start != len(self.text) or any(
            item.range[0] < start or item.range[1] > end
            for group in (self.anchors, self.anchor_gaps)
            for item in group
        ):
            raise ValueError("invalid_element_range")
        return self


class Page(_Evidence):
    page: StrictInt = Field(ge=1)
    width: _Size | None = None
    height: _Size | None = None
    rotation: StrictInt | None = None
    cropbox: _Box | None = None
    extraction_path: Literal["native", "mixed", "full"] | None = None
    anchor_coverage: AnchorCoverage | None = None
    ocr_diagnostics: OcrDiagnostics | None = None
    elements: list[Element]

    @model_validator(mode="after")
    def _frame(self) -> Self:
        if (self.width is None) != (self.height is None) or self.rotation not in (
            None,
            0,
            90,
            180,
            270,
        ):
            raise ValueError("invalid_page_frame")
        return self


class Metadata(_Evidence):
    schema_version: StrictInt = Field(ge=1, le=1)
    job_id: UUID
    document_id: UUID
    source_sha256: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")
    target_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    target_artifact: Literal["target.pdf"] | None = None
    target_kind: Literal["original", "normalized"] | None = None
    engine: str | None = None
    render_dpi: StrictInt | None = Field(default=None, gt=0)
    requested_precision: Literal["block", "character"] | None = None
    coordinates: Literal["pymupdf-unrotated-crop-points"] = "pymupdf-unrotated-crop-points"
    offsets: Literal["unicode-codepoints-half-open"] = "unicode-codepoints-half-open"
    page_count: _Count | None = None
    pages: list[Page]

    @model_validator(mode="after")
    def _page_numbers(self) -> Self:
        numbers = {p.page for p in self.pages}
        if len(numbers) != len(self.pages) or (
            self.page_count is not None
            and (self.page_count != len(numbers) or max(numbers, default=0) > self.page_count)
        ):
            raise ValueError("invalid_page_numbers")
        return self


@dataclass(frozen=True)
class Location:
    page: int
    anchor: Anchor
    element_id: str | None = None
    outside_page: bool = False

    @property
    def range(self) -> tuple[int, int]:
        return self.anchor.range


@dataclass(frozen=True)
class Finding:
    """Review evidence for an original Markdown span, never publication approval.

    Missing means some non-space text lacks a location. Ambiguous includes
    coarse, competing, unresolved or overhanging evidence. Estimated means at
    least one location uses approximate geometry. Flags can overlap.
    """

    label: str
    start: int
    end: int
    locations: tuple[Location, ...]
    source: str | None = None
    confidence: float | None = None
    missing: bool = False
    ambiguous: bool = False
    estimated: bool = False
    anchor_gaps: tuple[AnchorGap, ...] = ()


def _evidence(metadata: Metadata) -> Iterator[Location | AnchorGap]:
    for page in metadata.pages:
        for element in page.elements:
            yield from element.anchor_gaps
            for anchor in element.anchors:
                x0, y0, x1, y1 = anchor.bbox
                outside = (
                    x0 < 0
                    or y0 < 0
                    or (page.width is not None and x1 > page.width)
                    or (page.height is not None and y1 > page.height)
                )
                yield Location(page.page, anchor, element.id, outside)


def _finding(entity: Entity, matches: list[Location | AnchorGap]) -> Finding:
    locations = tuple(m for m in matches if isinstance(m, Location))
    gaps = tuple(m for m in matches if isinstance(m, AnchorGap))
    missing = any(g.coverage == "missing" for g in gaps)
    ambiguous = any(g.coverage == "line_only" or g.reason == "unresolved_alignment" for g in gaps)
    estimated = False
    covered = bytearray(len(entity.value))
    fine = bytearray(len(entity.value))
    previous: dict[str, Location] = {}
    for loc in locations:
        anchor = loc.anchor
        start, end = anchor.range
        # A word, its line and its characters are corroboration, not alternatives.
        other = previous.get(anchor.precision)
        if (
            other
            and other.range[1] > start
            and (other.page != loc.page or other.anchor.bbox != anchor.bbox)
        ):
            ambiguous = True
        if not other or other.range[1] < end:
            previous[anchor.precision] = loc
        ambiguous |= loc.outside_page
        # Legacy OCR characters came from split word boxes, before the flag existed.
        estimated |= anchor.estimated is True or (
            anchor.estimated is None and anchor.source == "ocr" and anchor.precision == "character"
        )
        left = max(start, entity.start) - entity.start
        right = min(end, entity.end) - entity.start
        covered[left:right] = b"\1" * (right - left)
        if anchor.precision != "line" and entity.start <= start and end <= entity.end:
            fine[left:right] = b"\1" * (right - left)

    for i, char in enumerate(entity.value):
        if not char.isspace():
            if not covered[i]:
                missing = True
            elif not fine[i]:
                ambiguous = True
    return Finding(
        entity.label,
        entity.start,
        entity.end,
        locations,
        source=entity.source,
        confidence=entity.confidence,
        missing=missing or not locations,
        ambiguous=ambiguous,
        estimated=estimated,
        anchor_gaps=gaps,
    )


@dataclass(frozen=True)
class SanitizedDocument:
    masked_text: str = field(repr=False)
    findings: tuple[Finding, ...]
    job_id: UUID
    target_sha256: str


@dataclass(frozen=True)
class Document:
    markdown: str = field(repr=False)
    metadata: Metadata = field(repr=False)
    _client: "Redaxa" = field(repr=False)

    def _recognize(self) -> SanitizedDocument:
        if self._client.managed_policy:
            text, entities = self._client._guard_document(self.markdown)
        else:
            entities = self._client.detect(self.markdown).entities
            text = decide(self._client.policy, self.markdown, entities, "document", None).require()
        evidence = sorted(_evidence(self.metadata), key=lambda item: item.range)
        findings = []
        cursor = 0
        active: list[Location | AnchorGap] = []
        for e in sorted(entities, key=lambda e: e.start):
            while cursor < len(evidence) and evidence[cursor].range[0] < e.end:
                active.append(evidence[cursor])
                cursor += 1
            active = [item for item in active if item.range[1] > e.start]
            findings.append(_finding(e, [item for item in active if item.range[0] < e.end]))
        return SanitizedDocument(
            text, tuple(findings), self.metadata.job_id, self.metadata.target_sha256
        )

    async def recognize(self) -> SanitizedDocument:
        return await asyncio.to_thread(self._recognize)


def parse(model, data):
    try:
        return model.model_validate_json(data)
    except ValidationError:
        raise RedaxaError("invalid_document_response") from None


class Documents:
    def __init__(self, client: "Redaxa", base: str, *, private_filenames: bool = False):
        self._private_filenames = private_filenames
        self.client = client
        self.base = base

    async def _fetch(self, path, method="GET", **kwargs):
        def request():
            return self.client._request(self.base, "/v1/" + path, method, **kwargs).content

        return await asyncio.to_thread(self.client._call, "documents", request)

    async def upload(self, path: str | Path) -> Upload:
        file = Path(path)
        # Query strings frequently reach proxy logs. Keyed uploads only need a format.
        filename = file.name
        if self._private_filenames:
            suffix = file.suffix.lower()
            if suffix not in {".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xps", ".oxps", ".epub"}:
                raise RedaxaError("unsupported_format")
            filename = "upload" + suffix
        data = await asyncio.to_thread(file.read_bytes)
        return parse(
            Upload,
            await self._fetch(
                "documents",
                "POST",
                params={"filename": filename},
                content=data,
                headers={"Content-Type": "application/octet-stream"},
            ),
        )

    async def submit(
        self,
        document_ids: list[UUID],
        *,
        precision: Literal["block", "character"] = "block",
        operation: Literal["extract", "normalize"] = "extract",
        notify: bool = False,
    ) -> Batch:
        return parse(
            Batch,
            await self._fetch(
                "jobs",
                "POST",
                json={
                    "document_ids": list(map(str, document_ids)),
                    "operation": operation,
                    "precision": precision,
                    "notify": notify,
                },
            ),
        )

    async def batch(self, batch_id: UUID | str) -> BatchStatus:
        return parse(BatchStatus, await self._fetch(f"batches/{UUID(str(batch_id))}"))

    async def status(self, job_id: UUID | str) -> Job:
        uid = UUID(str(job_id))
        job = parse(Job, await self._fetch(f"jobs/{uid}"))
        if uid != job.id:
            raise RedaxaError("job_mismatch")
        return job

    async def wait(
        self, job_id: UUID | str, *, timeout: float = 300, poll_interval: float = 1
    ) -> Job:
        async with asyncio.timeout(timeout):
            while True:
                job = await self.status(job_id)
                if job.status in ("failed", "succeeded"):
                    return job
                await asyncio.sleep(poll_interval)

    async def artifact(
        self, job: Job, name: Literal["metadata.json", "document.md", "target.pdf"]
    ) -> bytes:
        path = f"jobs/{job.id}/artifacts/{name}"
        if (
            name not in ("metadata.json", "document.md", "target.pdf")
            or job.status != "succeeded"
            or job.artifacts.get(name) != "/v1/" + path
        ):
            raise RedaxaError("invalid_artifact")
        data = await self._fetch(path)
        if name == "target.pdf" and hashlib.sha256(data).hexdigest() != job.target_sha256:
            raise RedaxaError("pdf_hash_mismatch")
        return data

    async def publish(self, review: PublicationReview) -> bytes:
        """Return a separate PDF after explicit review. Never infer approval from detection."""
        path = f"/v1/jobs/{review.job_id}/publish"
        # Older v1 services reject unknown fields. Keep default exports compatible.
        omit = set() if review.searchable else {"searchable"}
        if self.client._managed:
            base = self.base
            payload = {"json": review.model_dump(mode="json", exclude=omit)}
        else:
            if not self.client._publisher_url:
                raise RedaxaError("publisher_url_required")
            base = self.client._publisher_url
            job = await self.status(review.job_id)
            if job.status != "succeeded" or job.target_sha256 != review.target_sha256:
                raise RedaxaError("review_mismatch")
            target = await self.artifact(job, "target.pdf")
            payload = {
                "data": {"review": review.model_dump_json(exclude=omit)},
                "files": {"target": ("target.pdf", target, "application/pdf")},
            }

        def request():
            response = self.client._request(base, path, "POST", **payload)
            data = response.content
            digest = hashlib.sha256(data).hexdigest()
            if (
                response.status_code != 200
                or response.headers.get("content-type", "").split(";")[0] != "application/pdf"
                or not data.startswith(b"%PDF-")
                or digest == review.target_sha256
                or response.headers.get("x-redaxa-searchable", "false")
                != ("true" if review.searchable else "false")
                or digest != response.headers.get("x-redaxa-output-sha256")
            ):
                raise RedaxaError("invalid_publication")
            return data

        return await asyncio.to_thread(self.client._call, "documents", request)

    async def resume(
        self, job_id: UUID | str, *, timeout: float = 300, poll_interval: float = 1
    ) -> Document:
        job = await self.wait(job_id, timeout=timeout, poll_interval=poll_interval)
        if job.status == "failed":
            raise RedaxaError("extraction_failed")
        meta = parse(Metadata, await self.artifact(job, "metadata.json"))
        if (meta.job_id, meta.document_id, meta.target_sha256) != (
            job.id,
            job.document_id,
            job.target_sha256,
        ):
            raise RedaxaError("metadata_mismatch")
        try:
            text = (await self.artifact(job, "document.md")).decode("utf-8")
        except UnicodeError:
            raise RedaxaError("invalid_markdown") from None
        for page in meta.pages:
            for el in page.elements:
                start, end = el.range
                if end > len(text) or text[start:end] != el.text:
                    raise RedaxaError("invalid_coordinates")
        return Document(text, meta, self.client)

    async def extract(
        self,
        path: str | Path,
        *,
        precision: Literal["block", "character"] = "block",
        timeout: float = 300,
    ) -> Document:
        upload = await self.upload(path)
        batch = await self.submit([upload.document_id], precision=precision)
        if len(batch.jobs) != 1 or batch.jobs[0].document_id != upload.document_id:
            raise RedaxaError("submission_mismatch")
        return await self.resume(batch.jobs[0].job_id, timeout=timeout)

    async def sanitize(self, path: str | Path, **kwargs) -> SanitizedDocument:
        document = await self.extract(path, **kwargs)
        return await document.recognize()
