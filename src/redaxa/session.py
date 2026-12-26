"""Short-lived in-process mappings owned by a single trusted caller."""

import re
import secrets
from threading import RLock
from time import monotonic

from .policy import PrivacyViolation, replace_regions

_TOKEN = re.compile(r"\[RX_[0-9a-f]{32}\]")


class Session:
    def __init__(self, client, tenant_id, session_id, destinations, ttl):
        if not tenant_id or not session_id or not 0 < ttl <= 86400 or isinstance(destinations, str):
            raise ValueError("Invalid session settings")
        self.tenant_id = tenant_id
        self.session_id = session_id
        self._client = client
        self._destinations = frozenset(destinations)
        self._expires = monotonic() + ttl
        self._lock = RLock()
        self._tokens = {}
        self._originals = {}

    def close(self):
        with self._lock:
            self._expires = 0
            self._tokens.clear()
            self._originals.clear()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _check(self):
        if monotonic() >= self._expires:
            self.close()
            raise PrivacyViolation("session_expired")

    def pseudonymize(self, text: str) -> str:
        with self._lock:
            self._check()
            if "[RX_" in text:
                raise PrivacyViolation("reserved_placeholder")
            entities = self._client.detect(text).entities
            self._check()

            def token(entity, value):
                if value not in self._tokens:
                    key = f"[RX_{secrets.token_hex(16)}]"
                    self._tokens[value] = key
                    self._originals[key] = value
                return self._tokens[value]

            return replace_regions(text, entities, token)

    def restore(self, text: str, *, destination: str) -> str:
        with self._lock:
            self._check()
            if destination not in self._destinations:
                raise PrivacyViolation("unauthorized_destination")
            if "[RX_" in _TOKEN.sub("", text):
                raise PrivacyViolation("malformed_token")

            def lookup(match):
                if match[0] not in self._originals:
                    raise PrivacyViolation("unknown_token")
                return self._originals[match[0]]

            return _TOKEN.sub(lookup, text)
