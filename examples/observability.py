"""Run against the configured recognizer; no external telemetry backend required."""

import logging

from opentelemetry.sdk.logs import LoggerProvider
from opentelemetry.sdk.logs.export import InMemoryLogRecordExporter, SimpleLogRecordProcessor

from redaxa import Redaxa
from redaxa.integrations.logging import RedaxaLoggingHandler
from redaxa.integrations.opentelemetry import RedaxaLogExporter


def run(client):
    handler = RedaxaLoggingHandler(client, destination="support")
    logger = logging.Logger("support")
    logger.addHandler(handler)
    logger.info("Reply to %s", "demo@example.nl")

    sink = InMemoryLogRecordExporter()
    protected = RedaxaLogExporter(
        sink, client=client, service_name="support", destination="support", include_content=True
    )
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(protected))
    try:
        provider.get_logger("support").emit(body={"user": "demo@example.nl"})
        print("Exported:", len(sink.get_finished_logs()))
        print("Dropped:", handler.dropped + protected.dropped_count)
    finally:
        provider.shutdown()
        handler.close()


if __name__ == "__main__":
    with Redaxa() as client:
        run(client)
