"""A terminal JSONL handler, not a filter that mutates records for other handlers."""

import json
import logging
import sys
from typing import TextIO

from ._telemetry import exporting, protect_body


class RedaxaLoggingHandler(logging.Handler):
    """Write only the numeric level and protected message. Never call handleError."""

    def __init__(self, client, *, stream: TextIO | None = None, destination: str | None = None):
        super().__init__()
        self.client = client
        self.stream = sys.stderr if stream is None else stream
        self.destination = destination
        self.dropped = 0

    def emit(self, record: logging.LogRecord) -> None:
        if exporting.get():
            self.dropped += 1
            return
        token = exporting.set(True)
        try:
            if type(record.levelno) is not int or not 0 <= record.levelno <= 100:
                raise ValueError("Invalid log level")
            value = record.getMessage() if record.args else record.msg
            message = protect_body(self.client, value, self.destination)
            line = json.dumps({"level": record.levelno, "message": message}, allow_nan=False)
            self.stream.write(line + "\n")
            self.stream.flush()
        except Exception:
            # logging.Handler.handleError prints raw msg, args and exception data to stderr.
            self.dropped += 1
        finally:
            exporting.reset(token)
