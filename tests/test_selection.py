import httpx
import pytest
from fastapi.testclient import TestClient
from redaxa_recognizer import Recognizer, Settings
from redaxa_recognizer.api import create_app

from redaxa import Redaxa


def test_http_and_local_selection_agree():
    engine = Recognizer(Settings(model=None))
    text = "a@b.nl KvK: 12345678"
    with TestClient(create_app(engine)) as api:

        def transport(request):
            response = api.post(
                request.url.path,
                content=request.content,
                headers={"content-type": "application/json"},
            )
            return httpx.Response(response.status_code, content=response.content)

        for client in (Redaxa.local(engine), Redaxa(transport=httpx.MockTransport(transport))):
            with client:
                assert client.mask(text, entities=["EMAIL"]) == "[EMAIL] KvK: 12345678"
                selected = client.detect(text, entities=["KVK"])
                assert [e.label for e in selected.entities] == ["KVK"]
                with pytest.raises(ValueError):
                    client.mask(text, entities=[])
