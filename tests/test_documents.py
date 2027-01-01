import asyncio
import hashlib
import json
from uuid import uuid4

import httpx
import pytest

from redaxa import Redaxa, RedaxaError
from redaxa.documents import Document, Metadata, parse
from redaxa.policy import Policy, PrivacyViolation, Rule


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
        assert not (finding.missing or finding.ambiguous or finding.estimated)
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


@pytest.fixture
def evidence():
    text = "ID XX YY ZZ"
    element = dict(
        id="p1-b1",
        type="text",
        text_source="pp_structure",
        precision="block",
        range=[0, len(text)],
        text=text,
        bbox=[0, 1, 80, 12],
        anchors=[
            dict(range=[0, 5], source="ocr", precision="line", bbox=[0, 1, 50, 12], confidence=0.9),
            dict(range=[0, 2], source="ocr", precision="word", bbox=[0, 1, 20, 12]),
            dict(
                range=[0, 1],
                source="ocr",
                precision="character",
                bbox=[0, 1, 10, 12],
                estimated=True,
            ),
            dict(range=[1, 2], source="ocr", precision="character", bbox=[10, 1, 20, 12]),
            dict(range=[9, 11], source="ocr", precision="word", bbox=[60, 1, 80, 12]),
            dict(range=[9, 11], source="ocr", precision="word", bbox=[60, 20, 80, 25]),
        ],
        anchor_gaps=[
            dict(range=[3, 5], coverage="line_only", reason="no_word_geometry"),
            dict(range=[6, 8], coverage="missing", reason="unresolved_alignment"),
        ],
    )
    page = dict(
        page=1,
        width=100,
        height=200,
        rotation=90,
        cropbox=[-1, 0, 99, 200],
        extraction_path="full",
        elements=[element],
        anchor_coverage=dict(words=4, native=0, ocr_only=2, mixed=0, line_only=1, missing=1),
    )
    return dict(
        schema_version=1,
        job_id=str(uuid4()),
        document_id=str(uuid4()),
        target_sha256="a" * 64,
        coordinates="pymupdf-unrotated-crop-points",
        offsets="unicode-codepoints-half-open",
        requested_precision="character",
        page_count=1,
        pages=[page],
    )


def test_document_evidence_and_finding_flags(evidence):
    metadata = parse(Metadata, json.dumps(evidence))
    assert metadata.model_dump(mode="json", exclude_unset=True) == evidence
    (page,) = metadata.pages
    assert page.anchor_coverage.line_only == 1
    text = page.elements[0].text
    calls = []

    def respond(request):
        calls.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "entities": [
                    dict(
                        label="ID", value=text[a:b], start=a, end=b, source="model", confidence=0.8
                    )
                    for a, b in [(0, 8), (0, 2), (1, 2), (3, 5), (6, 8), (9, 11)]
                ]
            },
        )

    with Redaxa(api_key="", transport=httpx.MockTransport(respond)) as client:
        document = Document(text, metadata, client)
        result = asyncio.run(document.recognize())
        assert calls == ["/v1/detect"]
        partial, word, legacy, line, missing, competing = result.findings
        assert partial.missing and partial.estimated and len(partial.anchor_gaps) == 2
        assert word.source == "model" and word.confidence == 0.8
        assert word.estimated and not word.ambiguous and not word.missing
        assert len(word.locations) == 4 and not word.anchor_gaps
        assert word.locations[0].element_id == "p1-b1"
        assert line.locations[0].anchor.confidence == 0.9
        assert legacy.estimated and not legacy.ambiguous
        assert line.ambiguous and not line.missing and not line.estimated
        assert missing.missing and missing.ambiguous and not missing.locations
        assert missing.anchor_gaps[0].reason == "unresolved_alignment"
        assert competing.ambiguous and not competing.missing
        assert text not in repr(result)
        client.policy = Policy(policies=(Rule(name="deny", targets=("document",), action="block"),))
        with pytest.raises(PrivacyViolation, match="policy_denied"):
            asyncio.run(document.recognize())


@pytest.mark.parametrize(
    "key,value",
    [
        ("coordinates", "screen"),
        ("offsets", "utf16"),
        ("page_count", 2),
        ("width", -1),
        ("height", "200"),
        ("rotation", 45),
        ("words", 3),
        ("range", [-1, 2]),
        ("range", [0, 12]),
        ("bbox", [1, 1, 0, 2]),
        ("bbox", [0, 1, float("inf"), 3]),
        ("estimated", "false"),
        ("confidence", 1.1),
        ("gap", [6, 12]),
    ],
)
def test_invalid_review_evidence_is_rejected_without_text(evidence, key, value):
    page = evidence["pages"][0]
    element = page["elements"][0]
    if key == "gap":
        element["anchor_gaps"][0]["range"] = value
    elif key == "words":
        page["anchor_coverage"][key] = value
    elif key in page:
        page[key] = value
    elif key in evidence:
        evidence[key] = value
    else:
        element["anchors"][0][key] = value
    with pytest.raises(RedaxaError, match="invalid_document_response") as err:
        parse(Metadata, json.dumps(evidence))
    assert element["text"] not in str(err.value)


def test_managed_policy_does_not_fall_back_to_local_recognition(evidence):
    metadata = Metadata.model_validate(evidence)
    text = metadata.pages[0].elements[0].text
    result = dict(
        decision=dict(
            action="mask",
            content="[ID]",
            entity_counts={"ID": 1},
            policy_name="case",
            reason_code=None,
        ),
        spans=[dict(label="ID", start=0, end=2, source="regex", confidence=None)],
    )

    def evaluate(request):
        assert request.url.path == "/v1/guard/document"
        assert json.loads(request.content) == {"text": text}
        return httpx.Response(200, json=result)

    with Redaxa(api_key="test", managed_policy=True, transport=httpx.MockTransport(evaluate)) as c:
        document = Document(text, metadata, c)
        review = asyncio.run(document.recognize())
        assert review.masked_text == "[ID]" and review.findings[0].estimated
        result["spans"] = []
        with pytest.raises(RedaxaError, match="incomplete_findings"):
            asyncio.run(document.recognize())
        result["decision"].update(action="block", content=None, reason_code="policy_denied")
        with pytest.raises(PrivacyViolation, match="policy_denied"):
            asyncio.run(document.recognize())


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
