"""Extraction, resumption and review coordinates. No PDF bytes are modified."""

import asyncio
import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from pydantic import BaseModel, Field, ValidationError

from .policy import RedaxaError, decide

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


class Anchor(BaseModel):
    range: tuple[int, int]
    bbox: tuple[float, float, float, float]
    precision: str
    source: str


class Element(BaseModel):
    range: tuple[int, int]
    text: str = Field(repr=False)
    anchors: list[Anchor]


class Page(BaseModel):
    page: int
    elements: list[Element]


class Metadata(BaseModel):
    schema_version: Literal[1]
    job_id: UUID
    document_id: UUID
    target_sha256: str
    pages: list[Page]


@dataclass(frozen=True)
class Location:
    page: int
    anchor: Anchor


@dataclass(frozen=True)
class Finding:
    label: str
    start: int
    end: int
    locations: tuple[Location, ...]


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
        entities = self._client.detect(self.markdown).entities
        text = decide(self._client.policy, self.markdown, entities, "document", None).require()
        anchors = sorted(
            (
                Location(p.page, a)
                for p in self.metadata.pages
                for el in p.elements
                for a in el.anchors
            ),
            key=lambda loc: loc.anchor.range,
        )
        findings = []
        cursor = 0
        active = []
        for e in sorted(entities, key=lambda e: e.start):
            while cursor < len(anchors) and anchors[cursor].anchor.range[0] < e.end:
                active.append(anchors[cursor])
                cursor += 1
            active = [loc for loc in active if loc.anchor.range[1] > e.start]
            matches = tuple(loc for loc in active if loc.anchor.range[0] < e.end)
            findings.append(Finding(e.label, e.start, e.end, matches))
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
                if (
                    not 0 <= start <= end <= len(text)
                    or text[start:end] != el.text
                    or any(not start <= a.range[0] < a.range[1] <= end for a in el.anchors)
                ):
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
