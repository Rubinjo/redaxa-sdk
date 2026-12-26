import json

import httpx
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from redaxa import Redaxa
from redaxa.integrations.opentelemetry import RedaxaSpanExporter, RedaxaTelemetry

EMAIL = "user@example.nl"


def test_export(client):
    sink = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource({"private": EMAIL}))
    provider.add_span_processor(
        SimpleSpanProcessor(
            RedaxaSpanExporter(sink, client=client, service_name="example", include_content=True)
        )
    )
    client.telemetry = RedaxaTelemetry(tracer_provider=provider)
    with provider.get_tracer(EMAIL).start_as_current_span(EMAIL) as span:
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("gen_ai.input.messages", json.dumps([{"text": EMAIL}]))
        span.set_attribute("other", EMAIL)
        span.add_event(EMAIL)
        span.set_status(StatusCode.ERROR, EMAIL)
        client.guard(EMAIL, target="model.input")
    spans = sink.get_finished_spans()
    assert [s.name for s in spans] == ["redaxa.detect", "redaxa.guard", "chat"]
    encoded = encode_spans(spans).SerializeToString()
    assert EMAIL.encode() not in encoded and b"[REDACTED]" in encoded
    assert spans[1].parent.span_id == spans[2].context.span_id
    assert EMAIL not in str([s.to_json() for s in spans])
    assert "[REDACTED]" in spans[2].attributes["gen_ai.input.messages"]
    assert EMAIL in span.attributes["gen_ai.input.messages"]
    provider.shutdown()


def test_drop_and_metadata_only():
    sink = InMemorySpanExporter()
    provider = TracerProvider()
    with Redaxa(transport=httpx.MockTransport(lambda r: httpx.Response(503))) as client:
        for enabled in (True, False):
            provider.add_span_processor(
                SimpleSpanProcessor(
                    RedaxaSpanExporter(
                        sink, client=client, service_name="example", include_content=enabled
                    )
                )
            )
        with provider.get_tracer("test").start_as_current_span(EMAIL) as span:
            span.set_attribute("gen_ai.output.messages", EMAIL)
        assert len(sink.get_finished_spans()) == 1
        assert EMAIL not in sink.get_finished_spans()[0].to_json()
    provider.shutdown()


def test_example_fanout(monkeypatch, client):
    from pathlib import Path
    from runpy import run_path

    import requests

    configure = run_path(str(Path(__file__).parents[1] / "examples" / "telemetry.py"))["configure"]
    sent = {}

    def capture(self, request, **kwargs):
        sent[request.url] = request
        response = requests.Response()
        response.status_code = 200
        response._content = b""
        return response

    monkeypatch.setattr(requests.Session, "send", capture)
    for name in (
        "COLLECTOR_TRACES_URL",
        "OTEL_EXPORTER_OTLP_HEADERS",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS",
    ):
        monkeypatch.delenv(name, raising=False)
    lang = "https://langsmith.invalid/otel/v1/traces"
    dog = "https://datadog.invalid/v1/traces"
    monkeypatch.setenv("LANGSMITH_TRACES_URL", lang)
    monkeypatch.setenv("DATADOG_TRACES_URL", dog)
    monkeypatch.setenv("LANGSMITH_API_KEY", "test-lang")
    monkeypatch.setenv("DD_API_KEY", "test-dog")
    provider = TracerProvider()
    client.telemetry = configure(provider, "example")
    client.guard(EMAIL, target="tool.input")
    provider.shutdown()
    assert set(sent) == {lang, dog}
    assert sent[lang].headers["x-api-key"] == "test-lang" and "DD-API-KEY" not in sent[lang].headers
    assert sent[dog].headers["DD-API-KEY"] == "test-dog" and "x-api-key" not in sent[dog].headers
    for request in sent.values():
        assert b"redaxa.guard" in request.body and EMAIL.encode() not in request.body
