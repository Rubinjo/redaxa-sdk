import asyncio
import hashlib
import json
from uuid import uuid4

import httpx
import pytest

from redaxa import Redaxa, RedaxaError


def test_documents(engine, tmp_path):
    doc, job, batch = [str(uuid4()) for _ in range(3)]
    path = tmp_path / "example file.docx"
    path.write_bytes(b"input")
    text = "🏠\r\na@example.nl"
    digest = hashlib.sha256(b"pdf").hexdigest()
    prefix = f"/v1/jobs/{job}"
    record = dict(
        id=job,
        document_id=doc,
        batch_id=batch,
        status="queued",
        target_sha256=digest,
        artifacts={
            name: prefix + "/artifacts/" + name
            for name in ("document.md", "metadata.json", "target.pdf")
        },
    )
    anchor = dict(range=[3, len(text)], source="pdf_text", precision="word", bbox=[1, 2, 3, 4])
    element = dict(range=[3, len(text)], text=text[3:], anchors=[anchor])
    metadata = dict(
        schema_version=1,
        job_id=job,
        document_id=doc,
        target_sha256=digest,
        pages=[dict(page=2, elements=[element])],
    )

    def respond(req):
        match req.url.path:
            case "/v1/documents":
                assert req.content == b"input" and req.url.params["filename"] == path.name
                assert req.headers["content-type"] == "application/octet-stream"
                return httpx.Response(201, json=dict(document_id=doc, sha256="test"))
            case "/v1/jobs":
                assert json.loads(req.content)["document_ids"] == [doc]
                return httpx.Response(
                    202, json=dict(batch_id=batch, jobs=[dict(job_id=job, document_id=doc)])
                )
            case p if p == prefix:
                response = httpx.Response(200, json=record)
                if record["status"] == "queued":
                    record["status"] = "succeeded"
                return response
            case p if p.endswith("document.md"):
                return httpx.Response(200, content=text.encode())
            case p if p.endswith("metadata.json"):
                return httpx.Response(200, json=metadata)
            case p if p.endswith("target.pdf"):
                return httpx.Response(200, content=b"pdf")
            case _:
                raise AssertionError

    with Redaxa.local(engine, transport=httpx.MockTransport(respond)) as c:
        docs = c.documents
        result = asyncio.run(docs.sanitize(path, precision="character"))
        assert result.masked_text == "🏠\r\n[EMAIL]"
        finding = result.findings[0]
        assert finding.start == 3 and finding.locations[0].page == 2
        status = asyncio.run(docs.status(job))
        assert asyncio.run(docs.artifact(status, "target.pdf")) == b"pdf"
        status.target_sha256 = "wrong"
        with pytest.raises(RedaxaError, match="hash"):
            asyncio.run(docs.artifact(status, "target.pdf"))
        metadata["job_id"] = str(uuid4())
        with pytest.raises(RedaxaError, match="metadata"):
            asyncio.run(docs.resume(job))
        record["artifacts"]["metadata.json"] = "https://example.invalid"
        with pytest.raises(RedaxaError, match="artifact"):
            asyncio.run(docs.resume(job))
        record["status"] = "failed"
        with pytest.raises(RedaxaError, match="extraction"):
            asyncio.run(docs.resume(job))


def test_keyed_upload_keeps_identifying_filename_out_of_urls(tmp_path):
    path = tmp_path / "confidential-client.PDF"
    path.write_bytes(b"synthetic")

    def respond(request):
        assert str(request.url) == "https://example.org/api/v1/documents?filename=upload.pdf"
        assert request.headers["authorization"] == "Bearer synthetic"
        return httpx.Response(201, json={"document_id": str(uuid4()), "sha256": "a" * 64})

    with Redaxa(
        api_key="synthetic",
        documents_url="https://example.org/api",
        transport=httpx.MockTransport(respond),
    ) as client:
        asyncio.run(client.documents.upload(path))
        with pytest.raises(RedaxaError, match="unsupported_format"):
            asyncio.run(client.documents.upload(tmp_path / "private.name"))
