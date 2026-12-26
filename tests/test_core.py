import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from redaxa_recognizer.api import create_app

from redaxa import PrivacyViolation, Redaxa, RedaxaError

EMAIL = "hello@example.nl"


def test_real_recognizer(engine):
    with TestClient(create_app(engine)) as service:

        def request(req):
            assert req.headers["authorization"] == "Bearer test-key"
            res = service.post(req.url.path, json=json.loads(req.content))
            return httpx.Response(res.status_code, content=res.content)

        with Redaxa(api_key="test-key", transport=httpx.MockTransport(request)) as remote:
            text = f"🚀\r\n{EMAIL} {EMAIL}"
            assert remote.detect(text).entities[0].start == 3
            assert asyncio.run(remote.amask(text, "numbered")) == "🚀\r\n[EMAIL_1] [EMAIL_1]"
            assert asyncio.run(
                remote.aguard(text, target="model.input")
            ).require() == engine.sanitize(text)
            with pytest.raises(RedaxaError, match="too_long"):
                remote.detect("x" * 250001)


def test_policy(engine, tmp_path):
    path = tmp_path / "policy.yaml"
    path.write_text("""version: 1
policies:
  - name: deny-id
    targets: [tool.input]
    entities: [BSN]
    action: block
  - name: internal
    targets: [tool.input]
    destinations: [crm]
    entities: [EMAIL]
    action: allow
  - name: numbered
    targets: [tool.input]
    strategy: numbered
    action: mask
""")
    with Redaxa.local(engine, policy=path) as c:
        assert c.guard(EMAIL, target="tool.input", destination="crm").require() == EMAIL
        assert c.guard(EMAIL, target="tool.input").require() == "[EMAIL_1]"
        denial = c.guard(EMAIL + " BSN 123456782", target="tool.input")
        assert denial.blocked and denial.policy_name == "deny-id"
        assert EMAIL not in repr(denial)
        with pytest.raises(PrivacyViolation):
            denial.require()
        assert c.guard(EMAIL, target="telemetry").require() == "[REDACTED]"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, text=EMAIL),
        httpx.Response(
            200,
            json={"entities": [dict(label="EMAIL", start=0, end=1, value=EMAIL, source="regex")]},
        ),
        httpx.Response(302, headers={"Location": "https://untrusted.invalid"}),
    ],
)
def test_fail_closed(response):
    with Redaxa(transport=httpx.MockTransport(lambda req: response)) as c:
        assert c.guard(EMAIL, target="telemetry").action == "drop"
        assert c.guard(EMAIL, target="model.input").blocked
        with pytest.raises(RedaxaError) as error:
            c.detect(EMAIL)
        assert EMAIL not in str(error.value)


def test_session(client, monkeypatch):
    def new(tenant):
        return client.session(tenant_id=tenant, session_id="one", destinations={"crm"})

    with new("a") as first, new("b") as second:
        token = first.pseudonymize(EMAIL)
        assert EMAIL not in token
        assert token == first.pseudonymize(EMAIL) != second.pseudonymize(EMAIL)
        assert first.restore(token, destination="crm") == EMAIL
        with pytest.raises(PrivacyViolation):
            second.restore(token, destination="crm")
        with pytest.raises(PrivacyViolation):
            first.restore(token, destination="model")
        with pytest.raises(PrivacyViolation):
            first.pseudonymize(token)
        monkeypatch.setattr("redaxa.session.monotonic", lambda: float("inf"))
        with pytest.raises(PrivacyViolation):
            first.restore(token, destination="crm")
    with pytest.raises(PrivacyViolation):
        second.restore(token, destination="crm")


def test_overlap_and_adjacency():
    from redaxa import Entity, Policy, Rule
    from redaxa.policy import decide

    text = "abcdeX"

    def entity(start, end, label):
        return Entity(start=start, end=end, label=label, value=text[start:end], source="regex")

    policy = Policy(
        policies=[Rule(name="secret", targets=["model.input"], entities=["A"], action="redact")]
    )
    result = decide(
        policy, text, [entity(0, 2, "A"), entity(1, 5, "B"), entity(5, 6, "C")], "model.input", None
    )
    assert result.require() == "[REDACTED][C]"


def test_no_key_on_plain_http():
    with pytest.raises(ValueError, match="HTTPS"):
        Redaxa(recognizer_url="http://example.org", api_key="test-key")
