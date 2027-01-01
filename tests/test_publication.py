import asyncio
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from redaxa import PublicationReview, Redaxa, RedaxaError, Region

TARGET = b"%PDF-synthetic-target"
OUTPUT = b"%PDF-synthetic-output"


@pytest.fixture
def review():
    return PublicationReview(
        job_id=uuid4(),
        target_sha256=hashlib.sha256(TARGET).hexdigest(),
        regions=[Region(page=1, bbox=(1.5, 2, 34, 56))],
    )


def pdf(data=OUTPUT, media="application/pdf", digest=None):
    return httpx.Response(
        200,
        content=data,
        headers={
            "Content-Type": media,
            "X-Redaxa-Output-SHA256": digest or hashlib.sha256(data).hexdigest(),
        },
    )


@pytest.mark.parametrize("failure", ["job", "artifact", None])
def test_private_publisher(review, failure):
    requests = []
    job_path = f"/v1/jobs/{review.job_id}"
    target_path = job_path + "/artifacts/target.pdf"

    def respond(request):
        requests.append(request)
        assert "authorization" not in request.headers
        if request.url.path == job_path:
            return httpx.Response(
                200,
                json=dict(
                    id=str(review.job_id),
                    document_id=str(uuid4()),
                    batch_id=str(uuid4()),
                    status="succeeded",
                    target_sha256="b" * 64 if failure == "job" else review.target_sha256,
                    artifacts={"target.pdf": target_path},
                ),
            )
        if request.url.path == target_path:
            return httpx.Response(200, content=b"wrong" if failure else TARGET)
        assert str(request.url) == f"http://publisher{job_path}/publish"
        assert request.method == "POST"
        assert review.model_dump_json(exclude={"searchable"}).encode() in request.content
        assert b"searchable" not in request.content
        assert TARGET in request.content
        return pdf()

    with Redaxa(
        api_key="",
        documents_url="http://documents",
        publisher_url="http://publisher",
        transport=httpx.MockTransport(respond),
    ) as client:
        if failure:
            with pytest.raises(RedaxaError, match="mismatch"):
                asyncio.run(client.documents.publish(review))
            assert len(requests) == (1 if failure == "job" else 2)
        else:
            assert asyncio.run(client.documents.publish(review)) == OUTPUT


@pytest.mark.parametrize(
    "failure", [None, "type", "hash", "unchanged", "body", "error", "unexpected_ocr"]
)
def test_managed_publication(review, failure, monkeypatch):
    monkeypatch.setenv("REDAXA_PUBLISHER_URL", "http://private")

    def respond(request):
        assert str(request.url) == f"https://gateway/api/v1/jobs/{review.job_id}/publish"
        assert request.headers["authorization"] == "Bearer test"
        assert json.loads(request.content) == review.model_dump(mode="json", exclude={"searchable"})
        if failure == "unexpected_ocr":
            response = pdf()
            response.headers["X-Redaxa-Searchable"] = "true"
            return response
        if failure == "type":
            return pdf(media="text/html")
        if failure == "hash":
            return pdf(digest="0" * 64)
        if failure == "unchanged":
            return pdf(TARGET)
        if failure == "body":
            return pdf(b"private")
        if failure == "error":
            return httpx.Response(422, text="private")
        return pdf()

    with Redaxa(
        documents_url="https://gateway/api", api_key="test", transport=httpx.MockTransport(respond)
    ) as client:
        if failure:
            with pytest.raises(RedaxaError, match="invalid_publication|service_http_422"):
                asyncio.run(client.documents.publish(review))
        else:
            assert asyncio.run(client.documents.publish(review)) == OUTPUT


@pytest.mark.parametrize("confirmed", [True, False])
def test_searchable_opt_in(review, confirmed):
    review = review.model_copy(update={"searchable": True})

    def respond(request):
        assert json.loads(request.content)["searchable"] is True
        response = pdf()
        if confirmed:
            response.headers["X-Redaxa-Searchable"] = "true"
        return response

    with Redaxa(
        api_key="test", documents_url="https://gateway/api", transport=httpx.MockTransport(respond)
    ) as client:
        if confirmed:
            assert asyncio.run(client.documents.publish(review)) == OUTPUT
        else:
            with pytest.raises(RedaxaError, match="invalid_publication"):
                asyncio.run(client.documents.publish(review))


def test_explicit_destinations(review, monkeypatch):
    monkeypatch.delenv("REDAXA_PUBLISHER_URL", raising=False)
    with Redaxa(api_key="") as client, pytest.raises(RedaxaError, match="publisher_url_required"):
        asyncio.run(client.documents.publish(review))
    with pytest.raises(ValueError, match="Keyed publication"):
        Redaxa(publisher_url="https://private", api_key="key")


@pytest.mark.parametrize(
    "invalid",
    [
        {"regions": []},
        {"tenant_id": str(uuid4())},
        {"coordinates": "pixels"},
        {"regions": [{"page": 0, "bbox": [0, 0, 1, 1]}]},
        {"regions": [{"page": 1, "bbox": [1, 2, 1, 3]}]},
        {"regions": [{"page": 1, "bbox": [0, 2, float("inf"), 3]}]},
    ],
)
def test_invalid_manifest(review, invalid):
    with pytest.raises(ValidationError):
        PublicationReview.model_validate({**review.model_dump(), **invalid})


def test_website_publication_chapters(tmp_path):
    root = Path(__file__).resolve().parents[1]
    output = tmp_path / "sdk.json"
    subprocess.run([sys.executable, str(root / "scripts/build_docs.py"), str(output)], check=True)
    sections = json.loads(output.read_text(encoding="utf-8"))["sections"]
    chapters = {re.sub("[^a-z0-9]+", "-", item["title"].lower()): item["body"] for item in sections}
    assert len(chapters) == len(sections)
    for name in ("document-publication", "publication-api", "documents", "full-document-pipeline"):
        for link in re.findall(r"\]\(#([^)]+)\)", chapters[name]):
            assert link in chapters
    example = chapters["publication-api"].split("~~~json")[1].split("~~~")[0]
    review = PublicationReview.model_validate_json(example)
    assert review.regions[0].page == 1 and review.searchable
    assert "X-Redaxa-Searchable: true" in chapters["publication-api"]
    assert "searchable=True" in chapters["document-publication"]
    assert "async def publish(" in chapters["python-api"]
    assert "await client.documents.publish(review)" in chapters["document-publication"]
