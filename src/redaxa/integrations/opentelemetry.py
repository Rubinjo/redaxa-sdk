"""Opt-in instrumentation and a restrictive OTLP export boundary."""

from contextvars import ContextVar
from time import perf_counter

from opentelemetry import context, metrics, trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.trace import SpanContext, Status

from ..policy import GuardDecision

_exporting = ContextVar("redaxa_exporting", default=False)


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
        if _exporting.get():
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


def _context(ctx):
    if ctx is None:
        return None
    return SpanContext(ctx.trace_id, ctx.span_id, ctx.is_remote, ctx.trace_flags)


class RedaxaSpanExporter(SpanExporter):
    """Rebuild spans from a small allowlist. Content export is opt-in and fail closed."""

    def __init__(
        self,
        delegate: SpanExporter,
        *,
        service_name: str,
        client=None,
        include_content: bool = False,
        meter_provider=None,
    ):
        if include_content and client is None:
            raise ValueError("Content export requires a client")
        self.delegate = delegate
        self.client = client
        self.include_content = include_content
        self.resource = Resource({"service.name": service_name})
        self.dropped = metrics.get_meter("redaxa", meter_provider=meter_provider).create_counter(
            "redaxa.telemetry.dropped"
        )

    def _copy(self, span):
        original = span.attributes or {}
        attrs = {k: v for k, v in original.items() if k in _NUMERIC and type(v) is int}
        name = "operation"
        operation = original.get("gen_ai.operation.name")
        if operation in _OPERATIONS:
            attrs["gen_ai.operation.name"] = name = operation
        if original.get("redaxa.operation") in ("guard", "mask", "detect", "documents"):
            attrs["redaxa.operation"] = original["redaxa.operation"]
            name = "redaxa." + attrs["redaxa.operation"]
        if original.get("redaxa.action") in ("mask", "allow", "redact", "block", "detect", "drop"):
            attrs["redaxa.action"] = original["redaxa.action"]
        if self.include_content:
            import json

            from ._values import protect

            for key in _CONTENT.intersection(original):
                value = original[key]
                if not isinstance(value, str):
                    raise ValueError("Unsupported content")
                if value.lstrip().startswith(("{", "[")):
                    data = json.loads(value)
                    attrs[key] = json.dumps(
                        protect(self.client, data, "telemetry", protect_keys=True)
                    )
                else:
                    attrs[key] = self.client.guard(value, target="telemetry").require()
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

    def export(self, spans):
        if _exporting.get():
            return SpanExportResult.SUCCESS
        token = _exporting.set(True)
        suppression = context.attach(context.set_value(context._SUPPRESS_INSTRUMENTATION_KEY, True))
        try:
            safe = []
            for span in spans:
                try:
                    safe.append(self._copy(span))
                except Exception:
                    self.dropped.add(1)
            return self.delegate.export(safe) if safe else SpanExportResult.SUCCESS
        finally:
            context.detach(suppression)
            _exporting.reset(token)

    def force_flush(self, timeout_millis=30000):
        return self.delegate.force_flush(timeout_millis)

    def shutdown(self):
        self.delegate.shutdown()
