"""Application startup example. Configure one or more OTLP/HTTP trace destinations."""

import os

import requests
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from redaxa.integrations.opentelemetry import RedaxaSpanExporter, RedaxaTelemetry


def configure(provider: TracerProvider, service_name: str) -> RedaxaTelemetry:
    destinations = []
    if endpoint := os.getenv("LANGSMITH_TRACES_URL"):
        destinations.append((endpoint, {"x-api-key": os.environ["LANGSMITH_API_KEY"]}))
    if endpoint := os.getenv("DATADOG_TRACES_URL"):
        destinations.append(
            (endpoint, {"DD-API-KEY": os.environ["DD_API_KEY"], "DD-LLMObs-Enabled": "true"})
        )
    if any(not url.startswith("https://") for url, _ in destinations):
        raise ValueError("Cloud OTLP endpoints require HTTPS")
    if endpoint := os.getenv("COLLECTOR_TRACES_URL"):
        destinations.append((endpoint, {}))
    if not destinations:
        raise ValueError("Configure at least one OTLP trace destination")
    for endpoint, headers in destinations:
        session = requests.Session()
        session.trust_env = False
        session.max_redirects = 0
        exporter = OTLPSpanExporter(endpoint=endpoint, headers=headers, session=session)
        protected = RedaxaSpanExporter(exporter, service_name=service_name)
        provider.add_span_processor(BatchSpanProcessor(protected))
    return RedaxaTelemetry(tracer_provider=provider)
