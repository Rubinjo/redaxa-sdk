"""Opt-in instrumentation and a restrictive OTLP export boundary."""

from contextlib import contextmanager
from threading import Lock
from time import perf_counter

from opentelemetry import context, metrics, trace
from opentelemetry.logs import LogRecord
from opentelemetry.sdk.logs import ReadableLogRecord
from opentelemetry.sdk.logs.export import LogRecordExporter, LogRecordExportResult
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import SpanContext, Status

from ..policy import GuardDecision
from ._telemetry import exporting, protect_body


class RedaxaTelemetry:
    """Use application-owned providers. Never attach input, labels or exception strings."""

    def __init__(self, *, tracer_provider=None, meter_provider=None):
        self.tracer = trace.get_tracer("redaxa", tracer_provider=tracer_provider)
        meter = metrics.get_meter("redaxa", meter_provider=meter_provider)
        self.requests = meter.create_counter("redaxa.requests")
        self.duration = meter.create_histogram("redaxa.duration", unit="s")
        self.errors = meter.create_counter("redaxa.errors")
        self.findings = meter.create_counter("redaxa.findings")
        self.decisions = meter.create_counter("redaxa.decisions")

    def call(self, name, fn):
        if exporting.get():
            return fn()
        attrs = {"redaxa.operation": name}
        start = perf_counter()
        with self.tracer.start_as_current_span(
            "redaxa." + name,
            attributes=attrs,
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            self.requests.add(1, attrs)
            try:
                result = fn()
                if isinstance(result, GuardDecision):
                    self.decisions.add(1, {"redaxa.action": result.action})
                    span.set_attribute("redaxa.action", result.action)
                    span.set_attribute("redaxa.findings.count", result.findings_count)
                    if result.reason_code == "recognition_failed":
                        span.set_status(trace.StatusCode.ERROR)
                elif name == "detect":
                    self.findings.add(len(result.entities))
                    span.set_attribute("redaxa.findings.count", len(result.entities))
                elif name == "detect_batch":
                    total = sum(len(r.entities) for r in result)
                    self.findings.add(total)
                    span.set_attribute("redaxa.findings.count", total)
                elif name in ("guard_batch", "managed_guard_batch"):
                    span.set_attribute(
                        "redaxa.findings.count", sum(d.findings_count for d in result)
                    )
                    for decision in result:
                        self.decisions.add(1, {"redaxa.action": decision.action})
                        if decision.reason_code == "recognition_failed":
                            span.set_status(trace.StatusCode.ERROR)
                return result
            except Exception:
                self.errors.add(1, attrs)
                span.set_status(trace.StatusCode.ERROR)
                raise
            finally:
                self.duration.record(perf_counter() - start, attrs)


_OPERATIONS = {
    "chat",
    "generate_content",
    "invoke_agent",
    "execute_tool",
    "embeddings",
    "text_completion",
}
_CONTENT = {
    "gen_ai.input.messages",
    "gen_ai.output.messages",
    "gen_ai.tool.call.arguments",
    "gen_ai.tool.call.result",
}
_NUMERIC = {"gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "redaxa.findings.count"}
_SDK_OPERATIONS = {
    "guard",
    "mask",
    "detect",
    "documents",
    "managed_guard",
    "guard_batch",
    "mask_batch",
    "detect_batch",
    "managed_guard_batch",
}
_METADATA = _NUMERIC | {"gen_ai.operation.name", "redaxa.operation", "redaxa.action"}


def _context(ctx):
    if ctx is None:
        return None
    return SpanContext(ctx.trace_id, ctx.span_id, ctx.is_remote, ctx.trace_flags)


@contextmanager
def _suppress():
    token = exporting.set(True)
    suppression = context.attach(context.set_value(context._SUPPRESS_INSTRUMENTATION_KEY, True))
    try:
        yield
    finally:
        context.detach(suppression)
        exporting.reset(token)


class _Projection:
    """Rebuild both Python and wire records; never copy arbitrary input metadata."""

    def __init__(self, service_name, client, include_content, destination):
        if include_content and client is None:
            raise ValueError("Content export requires a client")
        self.client = client
        self.include_content = include_content
        self.destination = destination
        self.resource = Resource({"service.name": service_name})
        self.keys = _METADATA | _CONTENT if include_content else _METADATA

    def _attributes(self, original):
        attrs = {k: v for k, v in original.items() if k in _NUMERIC and type(v) is int}
        name = "operation"
        operation = original.get("gen_ai.operation.name")
        if operation in _OPERATIONS:
            attrs["gen_ai.operation.name"] = name = operation
        if original.get("redaxa.operation") in _SDK_OPERATIONS:
            attrs["redaxa.operation"] = original["redaxa.operation"]
            name = "redaxa." + attrs["redaxa.operation"]
        if original.get("redaxa.action") in ("mask", "allow", "redact", "block", "detect", "drop"):
            attrs["redaxa.action"] = original["redaxa.action"]
        if self.include_content:
            for key in _CONTENT.intersection(original):
                value = original[key]
                if not isinstance(value, str):
                    raise ValueError("Unsupported content")
                attrs[key] = protect_body(self.client, value, self.destination)
        return name, attrs

    def span(self, span):
        name, attrs = self._attributes(span.attributes or {})
        return ReadableSpan(
            name,
            context=_context(span.context),
            parent=_context(span.parent),
            resource=self.resource,
            attributes=attrs,
            status=Status(span.status.status_code),
            kind=span.kind,
            start_time=span.start_time,
            end_time=span.end_time,
        )

    def log(self, record):
        _, attrs = self._attributes(record.attributes or {})
        body = None
        if self.include_content:
            body = protect_body(self.client, record.body, self.destination)
        # Never inherit the exporting thread's span, trace state or baggage.
        span = trace.NonRecordingSpan(
            SpanContext(record.trace_id, record.span_id, False, record.trace_flags)
        )
        return ReadableLogRecord(
            log_record=LogRecord(
                timestamp=record.timestamp,
                observed_timestamp=record.observed_timestamp,
                context=trace.set_span_in_context(span, context.Context()),
                severity_number=record.severity_number,
                body=body,
                attributes=attrs,
            ),
            resource=self.resource,
        )


class _Exporter:
    def __init__(
        self,
        delegate,
        *,
        service_name: str,
        client=None,
        include_content: bool = False,
        destination: str | None = None,
        meter_provider=None,
    ):
        self.delegate = delegate
        self._projection = _Projection(service_name, client, include_content, destination)
        self.dropped = metrics.get_meter("redaxa", meter_provider=meter_provider).create_counter(
            "redaxa.telemetry.dropped"
        )
        self.dropped_count = 0
        self._lock = Lock()

    def _drop(self, count):
        with self._lock:
            self.dropped_count += count
        self.dropped.add(count)

    def _export(self, items, copy, result):
        if exporting.get():
            self._drop(len(items))
            return result.SUCCESS
        with _suppress():
            safe = []
            for item in items:
                try:
                    safe.append(copy(item))
                except Exception:
                    self._drop(1)
            if not safe:
                return result.SUCCESS
            try:
                if self.delegate.export(safe) == result.SUCCESS:
                    return result.SUCCESS
            except Exception:
                pass
            self._drop(len(safe))
            return result.FAILURE

    def force_flush(self, timeout_millis=30000):
        return self.delegate.force_flush(timeout_millis)

    def shutdown(self):
        self.delegate.shutdown()


class RedaxaSpanExporter(_Exporter, SpanExporter):
    """Rebuild spans from a small allowlist. Content export is opt-in and fail closed."""

    def export(self, spans):
        return self._export(spans, self._projection.span, SpanExportResult)


class RedaxaLogExporter(_Exporter, LogRecordExporter):
    """Export protected log bodies only by explicit opt-in; strip all free-form metadata."""

    def export(self, batch):
        return self._export(
            batch, lambda r: self._projection.log(r.log_record), LogRecordExportResult
        )

    def shutdown(self, timeout_millis=30000, **kwargs):
        self.delegate.shutdown(timeout_millis=timeout_millis, **kwargs)
