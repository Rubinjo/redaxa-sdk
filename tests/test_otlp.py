import gzip
from threading import Thread

import httpx
import pytest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
    ExportLogsServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from redaxa.integrations.otlp import RedaxaOTLPServer

EMAIL = "test@example.nl"


def test_loopback_protobuf_pipeline(client):
    sent = []

    def collector(request):
        sent.append(request)
        return httpx.Response(200)

    logs = ExportLogsServiceRequest()
    scope = logs.resource_logs.add().scope_logs.add()
    scope.scope.name = EMAIL
    record = scope.log_records.add(severity_text=EMAIL, severity_number=9, event_name=EMAIL)
    record.body.kvlist_value.values.add(key=EMAIL).value.string_value = EMAIL
    record.attributes.add(key=EMAIL).value.string_value = EMAIL
    scope.log_records.add().body.bytes_value = EMAIL.encode()
    traces = ExportTraceServiceRequest()
    spans = traces.resource_spans.add()
    spans.resource.attributes.add(key="service.name").value.string_value = EMAIL
    span = spans.scope_spans.add().spans.add(
        name=EMAIL,
        trace_id=b"t" * 16,
        span_id=b"s" * 8,
        parent_span_id=b"p" * 8,
        trace_state=EMAIL,
    )
    span.events.add(name=EMAIL)
    span.status.message = EMAIL
    span.attributes.add(key="gen_ai.input.messages").value.string_value = EMAIL
    span.attributes.add(key="gen_ai.operation.name").value.string_value = "chat"
    with (
        RedaxaOTLPServer(
            collector_url="https://collector.invalid",
            service_name="demo",
            port=0,
            client=client,
            include_content=True,
            transport=httpx.MockTransport(collector),
        ) as server,
        httpx.Client(
            base_url=f"http://127.0.0.1:{server.server_port}",
            trust_env=False,
            headers={"Content-Type": "application/x-protobuf", "Authorization": "private"},
        ) as http,
    ):
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = http.post(
                "/v1/logs",
                content=gzip.compress(logs.SerializeToString()),
                headers={"Content-Encoding": "gzip"},
            )
            assert result.status_code == 200
            partial = ExportLogsServiceResponse.FromString(result.content).partial_success
            assert partial.rejected_log_records == server.dropped == 1
            assert http.post("/v1/traces", content=traces.SerializeToString()).status_code == 200
            assert http.post("/v1/logs", content=b"\xff").status_code == 400
            assert http.post("/v1/metrics", content=b"").status_code == 404
            assert http.post("/v1/logs", headers={"Content-Type": "text/plain"}).status_code == 415
            assert server.failed_requests == 3
        finally:
            server.shutdown()
            thread.join()
    assert [r.url.path for r in sent] == ["/v1/logs", "/v1/traces"]
    for request in sent:
        assert "Authorization" not in request.headers
        assert b"[REDACTED]" in request.content and EMAIL.encode() not in request.content
    safe = ExportTraceServiceRequest.FromString(sent[1].content)
    projected = safe.resource_spans[0].scope_spans[0].spans[0]
    assert projected.name == "chat" and projected.parent_span_id == span.parent_span_id
    assert not projected.events and projected.trace_id == span.trace_id


def test_metadata_default_and_collector_failure():
    with pytest.raises(ValueError):
        RedaxaOTLPServer(collector_url="http://collector.invalid", service_name="demo")
    sent = []

    def collector(request):
        sent.append(request)
        return httpx.Response(503, text=EMAIL)

    logs = ExportLogsServiceRequest()
    logs.resource_logs.add().scope_logs.add().log_records.add().body.string_value = EMAIL
    with RedaxaOTLPServer(
        collector_url="http://127.0.0.1:5318",
        service_name="demo",
        port=0,
        transport=httpx.MockTransport(collector),
    ) as server:
        assert server.forward("/v1/logs", logs.SerializeToString()) is None
        assert server.dropped == 1
    assert len(sent) == 1 and EMAIL.encode() not in sent[0].content
