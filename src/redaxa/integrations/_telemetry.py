"""Content policy shared by logging, the line filter and OTel boundaries."""

import json
import math
from collections.abc import Mapping
from contextvars import ContextVar

from ..policy import PrivacyViolation

exporting = ContextVar("redaxa_exporting", default=False)


def unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise PrivacyViolation("duplicate_key")
        obj[key] = value
    return obj


def parse_json(value: str):
    return json.loads(value, object_pairs_hook=unique_object)


def protect_content(client, value, destination=None):
    """Guard one record atomically, including keys. Never stringify unsupported objects."""
    texts = []

    def collect(text):
        if text:
            texts.append(text)
        return text

    def visit(item, guard):
        if isinstance(item, str):
            return guard(item)
        if item is None or type(item) is bool:
            return item
        if type(item) in (int, float):
            if (type(item) is float and not math.isfinite(item)) or guard(str(item)) != str(item):
                raise PrivacyViolation("unsafe_numeric_field")
            return item
        if isinstance(item, (list, tuple)):
            return [visit(v, guard) for v in item]
        if isinstance(item, Mapping) and all(isinstance(k, str) for k in item):
            return unique_object((guard(k), visit(v, guard)) for k, v in item.items())
        raise PrivacyViolation("unsupported_content")

    # Snapshot before calling the service, so subsequent mutations cannot bypass protection.
    snapshot = visit(value, collect)
    if not texts:
        return snapshot
    if len(texts) == 1:
        decisions = [client.guard(texts[0], target="telemetry", destination=destination)]
    else:
        decisions = client.guard_batch(texts, target="telemetry", destination=destination)
    if len(decisions) != len(texts):
        raise PrivacyViolation("invalid_guard_batch")
    protected = iter(d.require() for d in decisions)
    return visit(snapshot, lambda text: next(protected) if text else "")


def protect_body(client, value, destination=None):
    # JSON encoded by tracing/logging libraries must be checked after unescaping.
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        return json.dumps(protect_content(client, parse_json(value), destination), allow_nan=False)
    return protect_content(client, value, destination)
