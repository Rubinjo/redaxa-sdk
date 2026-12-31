import asyncio
import os
from pathlib import Path
from typing import TYPE_CHECKING, get_args

import httpx
from pydantic import BaseModel

from .policy import Detection, GuardDecision, Policy, RedaxaError, Strategy, Target, decide

if TYPE_CHECKING:
    from redaxa_recognizer import Recognizer


class _Masked(BaseModel):
    text: str


def _selection(entities: list[str] | None) -> dict:
    if entities is None:
        return {}
    if (
        not isinstance(entities, list)
        or not 1 <= len(entities) <= 128
        or not all(isinstance(e, str) and e and e == e.strip() for e in entities)
    ):
        raise ValueError("Expected 1-128 nonempty entity labels")
    return {"entities": entities}


class Redaxa:
    def __init__(
        self,
        *,
        recognizer_url: str | None = None,
        documents_url: str | None = None,
        publisher_url: str | None = None,
        api_key: str | None = None,
        policy: Policy | str | Path | None = None,
        timeout: float = 30,
        transport: httpx.BaseTransport | None = None,
        engine: "Recognizer | None" = None,
        telemetry=None,
    ):
        from .documents import Documents

        self.policy = Policy.load(policy) if isinstance(policy, (str, Path)) else policy or Policy()
        self._engine = engine
        self.telemetry = telemetry
        self._recognizer = recognizer_url or os.getenv(
            "REDAXA_RECOGNIZER_URL", "http://127.0.0.1:8001"
        )
        docs = documents_url or os.getenv("REDAXA_DOCUMENTS_URL", "http://127.0.0.1:8000")
        key = os.getenv("REDAXA_API_KEY") if api_key is None else api_key
        # Keyed requests always use the authenticated documents gateway. Never send
        # its credentials or a managed target to a separately configured publisher.
        if key and publisher_url is not None:
            raise ValueError("Keyed publication uses documents_url")
        publisher = None if key else publisher_url or os.getenv("REDAXA_PUBLISHER_URL")
        urls = [docs] if engine is not None else [docs, self._recognizer]
        if publisher:
            urls.append(publisher)
        for url in urls:
            parsed = httpx.URL(url)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.host
                or parsed.userinfo
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("Invalid service base URL")
            if (
                key
                and parsed.scheme != "https"
                and parsed.host not in ("localhost", "127.0.0.1", "::1")
            ):
                raise ValueError("API keys require HTTPS outside loopback")
        self._http = httpx.Client(
            headers={"Authorization": f"Bearer {key}"} if key else {},
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )
        self._publisher_url = publisher
        self._managed = bool(key)
        self.documents = Documents(self, docs, private_filenames=bool(key))

    @classmethod
    def local(cls, engine: "Recognizer | None" = None, **kwargs):
        if engine is None:
            from redaxa_recognizer import Recognizer

            engine = Recognizer()
        return cls(engine=engine, **kwargs)

    def close(self):
        self._http.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _request(self, base, path, method="GET", **kwargs) -> httpx.Response:
        try:
            res = self._http.request(method, base.rstrip("/") + path, **kwargs)
        except (httpx.HTTPError, ValueError, UnicodeError):
            raise RedaxaError("transport_failed") from None
        if not res.is_success:
            raise RedaxaError(f"service_http_{res.status_code}")
        return res

    def _text(self, text, operation, **kwargs):
        if len(text) > 250_000:
            raise RedaxaError("text_too_long_use_local")
        return self._request(
            self._recognizer, "/v1/" + operation, "POST", json={"text": text, **kwargs}
        ).content

    def _call(self, name, fn):
        if self.telemetry is None:
            return fn()
        return self.telemetry.call(name, fn)

    def detect(self, text: str, *, entities: list[str] | None = None) -> Detection:
        selection = _selection(entities)

        def run():
            try:
                if self._engine is None:
                    result = Detection.model_validate_json(self._text(text, "detect", **selection))
                else:
                    result = Detection(entities=[e.model_dump() for e in self._engine.detect(text)])
                for e in result.entities:
                    if not e.start < e.end <= len(text) or e.value != text[e.start : e.end]:
                        raise RedaxaError("invalid_span")
                if entities is not None:
                    result = Detection(entities=[e for e in result.entities if e.label in entities])
                return result
            except RedaxaError:
                raise
            except Exception:
                raise RedaxaError("recognition_failed") from None

        return self._call("detect", run)

    def mask(
        self, text: str, strategy: Strategy | None = None, *, entities: list[str] | None = None
    ) -> str:
        selection = _selection(entities)
        if strategy is not None and strategy not in get_args(Strategy):
            raise ValueError("Unknown strategy")

        def run():
            try:
                if self._engine is None:
                    return _Masked.model_validate_json(
                        self._text(text, "mask", strategy=strategy, **selection)
                    ).text
                policy = self._engine.settings.masking
                if strategy:
                    policy = policy.model_copy(update={"strategy": strategy})
                if entities is not None:
                    from redaxa_recognizer.masking import mask

                    matches = [e for e in self._engine.detect(text) if e.label in entities]
                    return mask(text, matches, policy)
                return self._engine.sanitize(text, policy)
            except RedaxaError:
                raise
            except Exception:
                raise RedaxaError("masking_failed") from None

        return self._call("mask", run)

    def guard(
        self, content: str, *, target: Target, destination: str | None = None
    ) -> GuardDecision:
        if target not in get_args(Target):
            raise ValueError("Unknown privacy target")

        def run():
            try:
                return decide(
                    self.policy, content, self.detect(content).entities, target, destination
                )
            except RedaxaError:
                return GuardDecision(
                    "drop" if target == "telemetry" else "block",
                    None,
                    {},
                    "default",
                    "recognition_failed",
                )

        return self._call("guard", run)

    async def adetect(self, text: str, *, entities: list[str] | None = None) -> Detection:
        return await asyncio.to_thread(self.detect, text, entities=entities)

    async def amask(
        self, text: str, strategy: Strategy | None = None, *, entities: list[str] | None = None
    ) -> str:
        return await asyncio.to_thread(self.mask, text, strategy, entities=entities)

    async def aguard(
        self, content: str, *, target: Target, destination: str | None = None
    ) -> GuardDecision:
        return await asyncio.to_thread(self.guard, content, target=target, destination=destination)

    def session(self, *, tenant_id: str, session_id: str, destinations: set[str], ttl: float = 900):
        from .session import Session

        return Session(self, tenant_id, session_id, destinations, ttl)
