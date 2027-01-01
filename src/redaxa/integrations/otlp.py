"""Loopback-only OTLP/HTTP protobuf privacy boundary for local applications."""

import argparse
import gzip
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from io import BytesIO

import httpx
from opentelemetry import context, trace
from opentelemetry.exporter.otlp.proto.common.log_encoder import encode_logs
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.logs import LogRecord, SeverityNumber
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import (
    ExportLogsServiceRequest,
    ExportLogsServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags

from ..logs import client_options, open_client
from ._telemetry import unique_object
from .opentelemetry import _Projection, _suppress

_PROTO = "application/x-protobuf"
_MAX_BYTES = 4 * 1024 * 1024


def _value(value):
    field = value.WhichOneof("value")
    if field in ("string_value", "bool_value", "int_value", "double_value"):
        return getattr(value, field)
    if field == "array_value":
        return [_value(v) for v in value.array_value.values]
    if field == "kvlist_value":
        return unique_object((kv.key, _value(kv.value)) for kv in value.kvlist_value.values)
    if field is None:
        return None
    raise ValueError("Unsupported OTLP body")


def _context(trace_id, span_id, flags):
    if len(trace_id) not in (0, 16) or len(span_id) not in (0, 8):
        raise ValueError("Invalid OTLP ID")
    return SpanContext(
        int.from_bytes(trace_id), int.from_bytes(span_id), False, TraceFlags(flags & 1)
    )


def _project(projection, item, logs):
    attrs = unique_object(
        (a.key, _value(a.value)) for a in item.attributes if a.key in projection.keys
    )
    ctx = _context(item.trace_id, item.span_id, item.flags)
    if logs:
        return projection.log(
            LogRecord(
                context=trace.set_span_in_context(trace.NonRecordingSpan(ctx), context.Context()),
                timestamp=item.time_unix_nano,
                observed_timestamp=item.observed_time_unix_nano,
                severity_number=SeverityNumber(item.severity_number),
                body=_value(item.body) if projection.include_content else None,
                attributes=attrs,
            )
        )
    if not ctx.is_valid:
        raise ValueError("Missing span context")
    return projection.span(
        ReadableSpan(
            "operation",
            context=ctx,
            parent=_context(item.trace_id, item.parent_span_id, 0) if item.parent_span_id else None,
            resource=projection.resource,
            kind=SpanKind(max(0, item.kind - 1)),
            status=Status(StatusCode(item.status.code)),
            start_time=item.start_time_unix_nano,
            end_time=item.end_time_unix_nano,
            attributes=attrs,
        )
    )


def _records(data, logs):
    if logs:
        for resource in ExportLogsServiceRequest.FromString(data).resource_logs:
            for scope in resource.scope_logs:
                yield from scope.log_records
    else:
        for resource in ExportTraceServiceRequest.FromString(data).resource_spans:
            for scope in resource.scope_spans:
                yield from scope.spans


class _Handler(BaseHTTPRequestHandler):
    timeout = 10

    def log_message(self, *args):
        # BaseHTTPRequestHandler prints untrusted paths and parser errors.
        pass

    def send_error(self, code, *args, **kwargs):
        self.server.failed_requests += 1
        self._reply(code)

    def _reply(self, code, data=b""):
        self.send_response(code)
        self.send_header("Content-Type", _PROTO)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path not in ("/v1/logs", "/v1/traces"):
            return self.send_error(404)
        encoding = self.headers.get("Content-Encoding", "identity").lower()
        if self.headers.get_content_type() != _PROTO or encoding not in ("identity", "gzip"):
            return self.send_error(415)
        if (
            "Transfer-Encoding" in self.headers
            or len(self.headers.get_all("Content-Length", [])) != 1
        ):
            return self.send_error(411)
        try:
            size = int(self.headers["Content-Length"])
            if not 0 <= size <= _MAX_BYTES:
                return self.send_error(413)
            data = self.rfile.read(size)
            if len(data) != size:
                return self.send_error(400)
            if encoding == "gzip":
                with gzip.GzipFile(fileobj=BytesIO(data)) as stream:
                    data = stream.read(_MAX_BYTES + 1)
                if len(data) > _MAX_BYTES:
                    return self.send_error(413)
            with _suppress():
                response = self.server.forward(self.path, data)
        except Exception:
            return self.send_error(400)
        if response is None:
            return self.send_error(502)
        self._reply(200, response)


class RedaxaOTLPServer(HTTPServer):
    """Small synchronous sidecar. Only a freshly encoded projection reaches the Collector."""

    def __init__(
        self,
        *,
        collector_url: str,
        service_name: str,
        port: int = 4318,
        client=None,
        include_content: bool = False,
        destination: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        url = httpx.URL(collector_url)
        local = url.host in ("127.0.0.1", "localhost", "::1")
        if (
            not url.host
            or url.userinfo
            or url.query
            or url.fragment
            or not (url.scheme == "https" or (local and url.scheme == "http"))
        ):
            raise ValueError("Use a trusted HTTPS or loopback Collector base URL")
        if local and (url.port or 80) == port:
            raise ValueError("Use a separate Collector port")
        self.projection = _Projection(service_name, client, include_content, destination)
        self.collector = collector_url.rstrip("/")
        self.dropped = 0
        self.failed_requests = 0
        self.http = httpx.Client(transport=transport, trust_env=False, follow_redirects=False)
        super().__init__(("127.0.0.1", port), _Handler)

    def forward(self, path, data):
        logs = path == "/v1/logs"
        response = ExportLogsServiceResponse() if logs else ExportTraceServiceResponse()
        field = "rejected_log_records" if logs else "rejected_spans"
        safe = []
        rejected = 0
        for item in _records(data, logs):
            try:
                safe.append(_project(self.projection, item, logs))
            except Exception:
                rejected += 1
        self.dropped += rejected
        if safe:
            try:
                encoded = encode_logs(safe) if logs else encode_spans(safe)
                result = self.http.post(
                    self.collector + path,
                    content=encoded.SerializeToString(),
                    headers={"Content-Type": _PROTO},
                )
                result.raise_for_status()
                upstream = type(response).FromString(result.content)
                count = getattr(upstream.partial_success, field)
                if not 0 <= count <= len(safe):
                    raise ValueError("Invalid partial success")
                rejected += count
                self.dropped += count
            except Exception:
                self.dropped += len(safe)
                return None
        if rejected:
            setattr(response.partial_success, field, rejected)
        return response.SerializeToString()

    def handle_error(self, request, client_address):
        self.failed_requests += 1

    def server_close(self):
        self.http.close()
        super().server_close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--collector-url", required=True)
    parser.add_argument("--service-name", required=True)
    parser.add_argument("--port", type=int, default=4318)
    parser.add_argument("--include-content", action="store_true")
    client_options(parser)
    args = parser.parse_args()
    try:
        with (
            open_client(args) as client,
            RedaxaOTLPServer(
                collector_url=args.collector_url,
                service_name=args.service_name,
                port=args.port,
                client=client,
                include_content=args.include_content,
                destination=args.destination,
            ) as server,
        ):
            print(f"OTLP/HTTP listening on 127.0.0.1:{server.server_port}", file=sys.stderr)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            print(
                f"dropped={server.dropped} failed_requests={server.failed_requests}",
                file=sys.stderr,
            )
    except Exception:
        print("OTLP server failed", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
