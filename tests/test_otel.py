import json

import httpx
from opentelemetry.exporter.otlp.proto.common.log_encoder import encode_logs
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.logs import SeverityNumber
from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import (
    InMemoryLogRecordExporter,
    LogRecordExportResult,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from redaxa import Redaxa
from redaxa.integrations.opentelemetry import RedaxaLogExporter, RedaxaSpanExporter, RedaxaTelemetry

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


def test_log_projection_and_drop_count(client):
    provider = LoggerProvider(resource=Resource({"private": EMAIL}))
    sink = InMemoryLogRecordExporter()
    exporter = RedaxaLogExporter(sink, client=client, include_content=True, service_name="test")
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    logger = provider.get_logger(EMAIL)
    body = {EMAIL: [EMAIL, {"key": EMAIL}]}
    logger.emit(
        body=body,
        event_name=EMAIL,
        severity_number=SeverityNumber.WARN,
        severity_text=EMAIL,
        exception=ValueError(EMAIL),
        attributes={"private": EMAIL, "gen_ai.tool.call.result": EMAIL},
    )
    logger.emit(body=b"unsupported")
    logger.emit(body="{bad json " + EMAIL)
    records = sink.get_finished_logs()
    assert len(records) == 1 and exporter.dropped_count == 2
    assert records[0].log_record.severity_number == SeverityNumber.WARN
    encoded = encode_logs(records).SerializeToString()
    assert EMAIL.encode() not in encoded and encoded.count(b"[REDACTED]") == 4
    assert EMAIL in body
    metadata = InMemoryLogRecordExporter()
    RedaxaLogExporter(metadata, service_name="test").export(records)
    assert b"[REDACTED]" not in encode_logs(metadata.get_finished_logs()).SerializeToString()
    provider.shutdown()


def test_delegate_failure_is_counted_without_raw_retry(monkeypatch):
    sink = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(sink))
    provider.get_logger("app").emit(body=EMAIL)
    records = sink.get_finished_logs()
    exporter = RedaxaLogExporter(sink, service_name="test")
    calls = []

    def fail(batch):
        calls.extend(batch)
        raise RuntimeError(EMAIL)

    monkeypatch.setattr(sink, "export", fail)
    assert exporter.export(records) == LogRecordExportResult.FAILURE
    assert exporter.dropped_count == 1 and len(calls) == 1
    assert calls[0].log_record.body is None
    provider.shutdown()


def test_batch_telemetry_counts_each_finding_once(client):
    provider = TracerProvider()
    sink = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(RedaxaSpanExporter(sink, service_name="app")))
    client.telemetry = RedaxaTelemetry(tracer_provider=provider)
    client.guard_batch([EMAIL, EMAIL], target="model.input")
    client.mask_batch([EMAIL, EMAIL])
    spans = sink.get_finished_spans()
    assert [s.name for s in spans] == [
        "redaxa.detect_batch",
        "redaxa.guard_batch",
        "redaxa.mask_batch",
    ]
    assert spans[0].attributes["redaxa.findings.count"] == 2
    assert EMAIL.encode() not in encode_spans(spans).SerializeToString()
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
