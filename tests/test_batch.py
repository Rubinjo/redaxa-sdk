import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from redaxa_recognizer.api import create_app

from redaxa import Policy, Redaxa, RedaxaError, Rule

EMAIL = "customer@example.nl"
POLICY = Policy(
    policies=(Rule(name="deny", targets=("telemetry",), destinations=("logs",), action="drop"),)
)


def test_recognizer_contract(engine):
    texts = [f"🚀 {EMAIL} KvK: 12345678", "clean", f"{EMAIL} {EMAIL}"]
    calls = []
    with TestClient(create_app(engine)) as service:
        if "/v1/guard/batch" not in service.get("/openapi.json").json()["paths"]:
            pytest.skip("Recognizer predates batch and guard endpoints")

        def send(request):
            calls.append(request.url.path)
            body = json.loads(request.content)
            assert "policy" not in body
            response = service.post(request.url.path, json=body)
            return httpx.Response(response.status_code, content=response.content)

        with (
            Redaxa.local(engine, policy=POLICY) as local,
            Redaxa(api_key="key", policy=POLICY, transport=httpx.MockTransport(send)) as remote,
        ):
            assert (
                asyncio.run(remote.adetect_batch(texts, entities=["EMAIL"]))
                == [local.detect(t, entities=["EMAIL"]) for t in texts]
                == local.detect_batch(texts, entities=["EMAIL"])
            )
            assert (
                asyncio.run(remote.amask_batch(texts, "numbered", entities=["EMAIL"]))
                == ["🚀 [EMAIL_1] KvK: 12345678", "clean", "[EMAIL_1] [EMAIL_1]"]
                == local.mask_batch(texts, "numbered", entities=["EMAIL"])
            )
            options = dict(target="telemetry", destination="logs")
            decisions = asyncio.run(remote.aguard_batch(texts, **options))
            assert decisions == local.guard_batch(texts, **options)
            assert [r.action for r in decisions] == ["drop", "allow", "drop"]
            assert calls == ["/v1/detect/batch", "/v1/mask/batch", "/v1/detect/batch"]
            # Private HTTP can take a policy object, unlike the gateway.
            private = service.post(
                "/v1/guard/batch",
                json={"texts": texts, "policy": POLICY.model_dump(mode="json"), **options},
            )
            assert [r["action"] for r in private.json()["results"]] == ["drop", "allow", "drop"]
            assert asyncio.run(remote.amanaged_guard(EMAIL, **options)).require() == "[REDACTED]"
            managed = asyncio.run(remote.amanaged_guard_batch(texts, **options))
            assert [r.action for r in managed] == ["redact", "allow", "redact"]
            assert calls[-2:] == ["/v1/guard", "/v1/guard/batch"]


def test_managed_opt_in():
    calls = []

    def send(request):
        assert request.headers["Authorization"] == "Bearer key"
        calls.append((request.url.path, json.loads(request.content)))
        response = dict(
            action="mask",
            content="[EMAIL]",
            entity_counts={"EMAIL": 1},
            policy_name="workspace",
            reason_code=None,
        )
        return httpx.Response(
            200,
            headers={"X-Redaxa-Policy-Revision": "42"},
            json={"results": [response]} if request.url.path.endswith("/batch") else response,
        )

    with Redaxa(api_key="key", managed_policy=True, transport=httpx.MockTransport(send)) as client:
        decision = client.guard(EMAIL, target="telemetry", destination="log")
        assert decision.policy_revision == "42"
        assert client.guard_batch([EMAIL], target="telemetry") == [decision]
        assert calls == [
            ("/v1/guard", {"text": EMAIL, "target": "telemetry", "destination": "log"}),
            ("/v1/guard/batch", {"texts": [EMAIL], "target": "telemetry"}),
        ]
    with pytest.raises(ValueError):
        Redaxa(api_key="key", policy=POLICY, managed_policy=True)
    with pytest.raises(ValueError):
        Redaxa(api_key="", managed_policy=True)
    with Redaxa(api_key="") as client, pytest.raises(ValueError):
        client.managed_guard(EMAIL, target="telemetry")


def test_limits_and_validation(client):
    for bad in ([], [""], ["a", None], "abc", ["x"] * 101, ["🚀" * 250000, "a"]):
        for method in (client.detect_batch, client.mask_batch):
            with pytest.raises(ValueError):
                method(bad)
        with pytest.raises(ValueError):
            client.guard_batch(bad, target="telemetry")
    with pytest.raises(ValueError):
        client.mask_batch(["ok"], "invalid")
    with pytest.raises(ValueError):
        client.detect_batch(["ok"], entities=[])
    with pytest.raises(ValueError):
        client.guard_batch(["ok"], target="invalid")
    with Redaxa(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"results": [{"text": "ok"}] * 100})
        )
    ) as remote:
        assert len(remote.mask_batch(["🚀" * 2500] * 100)) == 100


def test_fail_closed_batch_and_managed():
    def send(request):
        if request.url.path == "/v1/detect/batch":
            entity = dict(label="EMAIL", start=0, end=3, value=EMAIL, source="regex")
            return httpx.Response(200, json={"results": [{"entities": [entity]}]})
        invalid = dict(
            action="block", content=EMAIL, entity_counts={}, policy_name="p", reason_code=None
        )
        if request.url.path == "/v1/guard":
            return httpx.Response(200, json=invalid)
        return httpx.Response(200, json={"results": []})

    with Redaxa(api_key="key", transport=httpx.MockTransport(send)) as client:
        for method in (client.detect_batch, client.mask_batch):
            with pytest.raises(RedaxaError) as error:
                method([EMAIL])
            assert EMAIL not in str(error.value)
        assert client.guard_batch([EMAIL], target="telemetry")[0].action == "drop"
        assert client.managed_guard(EMAIL, target="model.input").blocked
        results = client.managed_guard_batch([EMAIL, "ok"], target="telemetry")
        assert len(results) == 2 and all(d.blocked and d.action == "drop" for d in results)
