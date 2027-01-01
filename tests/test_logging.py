import io
import json
import logging
import sys

import httpx

from redaxa import Redaxa, logs
from redaxa.integrations.logging import RedaxaLoggingHandler

EMAIL = "hello@example.nl"


def test_handler_omits_raw_record_and_fails_closed(client, capsys):
    output = io.StringIO()
    handler = RedaxaLoggingHandler(client, stream=output)
    logger = logging.Logger(EMAIL)
    logger.addHandler(handler)
    try:
        raise RuntimeError(EMAIL)
    except RuntimeError:
        logger.exception("email=%s", EMAIL, extra={"private": EMAIL}, stack_info=True)
    body = {EMAIL: ["reply to " + EMAIL, True, None]}
    logger.info(body)
    logger.info("invalid %d", EMAIL)
    logger.info({EMAIL: "one", "other@example.nl": "two"})
    assert [json.loads(line) for line in output.getvalue().splitlines()] == [
        {"level": 40, "message": "email=[REDACTED]"},
        {"level": 20, "message": {"[REDACTED]": ["reply to [REDACTED]", True, None]}},
    ]
    assert handler.dropped == 2 and EMAIL in body
    assert EMAIL not in capsys.readouterr().err


def test_handler_managed_policy_no_recursive_or_raw_fallback():
    output = io.StringIO()
    logger = logging.Logger("app")
    calls = []

    def send(request):
        calls.append(request.url.path)
        logger.info("transport %s", EMAIL)
        return httpx.Response(503, text=EMAIL)

    with Redaxa(api_key="key", managed_policy=True, transport=httpx.MockTransport(send)) as client:
        handler = RedaxaLoggingHandler(client, stream=output)
        logger.addHandler(handler)
        logger.info(EMAIL)
        logger.info({"user": EMAIL})
        assert calls == ["/v1/guard", "/v1/guard/batch"]
        assert handler.dropped == 4 and not output.getvalue()


def test_jsonl_cli_drops_whole_lines(client, monkeypatch, capsys):
    data = (
        b'{"user":"hello\\u0040example.nl","ok":[null,true,42]}\n'
        b'{"key":"hello@example.nl","key":42}\n{"a":NaN}\n'
        b'{"user":"hello@example.nl","bsn":123456782}\n'
        b"not json hello@example.nl\n\xff\n"
    )
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(data)))
    monkeypatch.setattr(sys, "argv", ["redaxa-logs", "--format", "jsonl"])
    monkeypatch.setattr(logs, "open_client", lambda args: client)
    assert logs.main() == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"user": "[REDACTED]", "ok": [None, True, 42]}
    assert captured.err == "dropped=5\n"


def test_text_stream_never_outputs_truncated_line(client):
    source = io.BytesIO(b"x" * 1_000_002 + b"secret\nhello@example.nl\r\nlast")
    out = io.BytesIO()
    assert logs.filter_logs(client, source, out, jsonl=False) == 1
    assert out.getvalue() == b"[REDACTED]\nlast\n"
