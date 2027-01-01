import asyncio
import os
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, get_args

import httpx
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, ValidationError

from .policy import (
    Action,
    Detection,
    Entity,
    GuardDecision,
    Policy,
    RedaxaError,
    Strategy,
    Target,
    decide,
)

if TYPE_CHECKING:
    from redaxa_recognizer import Recognizer


class _Masked(BaseModel):
    text: str


class _Guarded(BaseModel):
    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    action: Action
    content: str | None
    entity_counts: dict[str, NonNegativeInt]
    policy_name: str = Field(min_length=1)
    reason_code: str | None

    def decision(self, revision: str | None) -> GuardDecision:
        if (self.action in ("block", "drop")) != (self.content is None):
            raise RedaxaError("invalid_decision")
        return GuardDecision(**self.model_dump(), policy_revision=revision)


class _DocumentDecision(BaseModel):
    decision: _Guarded
    spans: list[dict[str, object]]


class _Batch[T](BaseModel):
    results: list[T]

    def checked(self, size: int) -> list[T]:
        if len(self.results) != size:
            raise RedaxaError("invalid_batch_size")
        return self.results


def _texts(texts: list[str]) -> list[str]:
    if not isinstance(texts, list) or not 1 <= len(texts) <= 100:
        raise ValueError("Expected 1-100 texts")
    items = texts.copy()
    if not all(isinstance(text, str) and text for text in items):
        raise ValueError("Expected nonempty strings")
    if sum(map(len, items)) > 250_000:
        raise ValueError("Batch exceeds 250000 Unicode code points")
    return items


def _failure(target: Target) -> GuardDecision:
    return GuardDecision(
        "drop" if target == "telemetry" else "block", None, {}, "default", "recognition_failed"
    )


def _checked_detection(text: str, result: Detection, entities: list[str] | None) -> Detection:
    for e in result.entities:
        if not e.start < e.end <= len(text) or e.value != text[e.start : e.end]:
            raise RedaxaError("invalid_span")
    if entities is not None:
        return Detection(entities=[e for e in result.entities if e.label in entities])
    return result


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
        managed_policy: bool = False,
        timeout: float = 30,
        transport: httpx.BaseTransport | None = None,
        engine: "Recognizer | None" = None,
        telemetry=None,
    ):
        from .documents import Documents

        key = os.getenv("REDAXA_API_KEY") if api_key is None else api_key
        if managed_policy and (engine is not None or not key or policy is not None):
            raise ValueError("managed_policy requires a keyed HTTP client without a local policy")
        self.managed_policy = managed_policy
        self.policy = Policy.load(policy) if isinstance(policy, (str, Path)) else policy or Policy()
        self._engine = engine
        self.telemetry = telemetry
        self._recognizer = recognizer_url or os.getenv(
            "REDAXA_RECOGNIZER_URL", "http://127.0.0.1:8001"
        )
        docs = documents_url or os.getenv("REDAXA_DOCUMENTS_URL", "http://127.0.0.1:8000")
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
        if kwargs.get("managed_policy"):
            raise ValueError("managed_policy requires a keyed HTTP client")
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

    def _guard_document(self, text: str) -> tuple[str, list[Entity]]:
        try:
            result = _DocumentDecision.model_validate_json(self._text(text, "guard/document"))
            output = result.decision.decision(None).require()
            entities = []
            for span in result.spans:
                start, end = span.get("start"), span.get("end")
                if (
                    type(start) is not int
                    or type(end) is not int
                    or not 0 <= start < end <= len(text)
                ):
                    raise RedaxaError("invalid_span")
                entities.append(Entity.model_validate({**span, "value": text[start:end]}))
            if dict(Counter(e.label for e in entities)) != result.decision.entity_counts:
                raise RedaxaError("incomplete_findings")
            return output, entities
        except ValidationError:
            raise RedaxaError("invalid_document_decision") from None

    def _local_detection(self, text):
        return Detection(entities=[e.model_dump() for e in self._engine.detect(text)])

    def detect(self, text: str, *, entities: list[str] | None = None) -> Detection:
        selection = _selection(entities)

        def run():
            try:
                if self._engine is None:
                    result = Detection.model_validate_json(self._text(text, "detect", **selection))
                else:
                    result = self._local_detection(text)
                return _checked_detection(text, result, entities)
            except RedaxaError:
                raise
            except Exception:
                raise RedaxaError("recognition_failed") from None

        return self._call("detect", run)

    def detect_batch(
        self, texts: list[str], *, entities: list[str] | None = None
    ) -> list[Detection]:
        items = _texts(texts)
        selection = _selection(entities)

        def run():
            try:
                if self._engine is not None:
                    return [
                        _checked_detection(text, self._local_detection(text), entities)
                        for text in items
                    ]
                response = self._request(
                    self._recognizer, "/v1/detect/batch", "POST", json={"texts": items, **selection}
                )
                results = (
                    _Batch[Detection].model_validate_json(response.content).checked(len(items))
                )
                return [
                    _checked_detection(text, result, entities)
                    for text, result in zip(items, results, strict=True)
                ]
            except RedaxaError:
                raise
            except Exception:
                raise RedaxaError("recognition_failed") from None

        return self._call("detect_batch", run)

    def _local_mask(self, text, strategy, entities):
        policy = self._engine.settings.masking
        if strategy:
            policy = policy.model_copy(update={"strategy": strategy})
        if entities is not None:
            from redaxa_recognizer.masking import mask

            matches = [e for e in self._engine.detect(text) if e.label in entities]
            return mask(text, matches, policy)
        return self._engine.sanitize(text, policy)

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
                return self._local_mask(text, strategy, entities)
            except RedaxaError:
                raise
            except Exception:
                raise RedaxaError("masking_failed") from None

        return self._call("mask", run)

    def mask_batch(
        self,
        texts: list[str],
        strategy: Strategy | None = None,
        *,
        entities: list[str] | None = None,
    ) -> list[str]:
        items = _texts(texts)
        selection = _selection(entities)
        if strategy is not None:
            if strategy not in get_args(Strategy):
                raise ValueError("Unknown strategy")
            selection["strategy"] = strategy

        def run():
            try:
                if self._engine is not None:
                    return [self._local_mask(text, strategy, entities) for text in items]
                response = self._request(
                    self._recognizer, "/v1/mask/batch", "POST", json={"texts": items, **selection}
                )
                results = _Batch[_Masked].model_validate_json(response.content).checked(len(items))
                return [r.text for r in results]
            except RedaxaError:
                raise
            except Exception:
                raise RedaxaError("masking_failed") from None

        return self._call("mask_batch", run)

    def guard(
        self, content: str, *, target: Target, destination: str | None = None
    ) -> GuardDecision:
        if self.managed_policy:
            return self.managed_guard(content, target=target, destination=destination)
        if target not in get_args(Target):
            raise ValueError("Unknown privacy target")

        def run():
            try:
                return decide(
                    self.policy, content, self.detect(content).entities, target, destination
                )
            except RedaxaError:
                return _failure(target)

        return self._call("guard", run)

    def guard_batch(
        self, texts: list[str], *, target: Target, destination: str | None = None
    ) -> list[GuardDecision]:
        if self.managed_policy:
            return self.managed_guard_batch(texts, target=target, destination=destination)
        if target not in get_args(Target):
            raise ValueError("Unknown privacy target")
        items = _texts(texts)

        def run():
            try:
                results = self.detect_batch(items)
                return [
                    decide(self.policy, text, result.entities, target, destination)
                    for text, result in zip(items, results, strict=True)
                ]
            except RedaxaError:
                return [_failure(target) for _ in items]

        return self._call("guard_batch", run)

    def _gateway_guard(
        self, texts: list[str], target: Target, destination: str | None, *, batch: bool
    ):
        if not self._managed or self._engine is not None:
            raise ValueError("Managed guard requires a keyed HTTP client")
        if target not in get_args(Target):
            raise ValueError("Unknown privacy target")
        payload = {"texts": texts} if batch else {"text": texts[0]}
        payload["target"] = target
        if destination is not None:
            if not isinstance(destination, str) or not 1 <= len(destination) <= 256:
                raise ValueError("Expected a destination of 1-256 characters")
            payload["destination"] = destination
        try:
            path = "/v1/guard/batch" if batch else "/v1/guard"
            response = self._request(self._recognizer, path, "POST", json=payload)
            revision = response.headers.get("X-Redaxa-Policy-Revision")
            if not batch:
                return _Guarded.model_validate_json(response.content).decision(revision)
            results = _Batch[_Guarded].model_validate_json(response.content).checked(len(texts))
            return [result.decision(revision) for result in results]
        except Exception:
            # A bad response invalidates the whole batch. Never retry under local rules.
            return [_failure(target) for _ in texts] if batch else _failure(target)

    def managed_guard(
        self, content: str, *, target: Target, destination: str | None = None
    ) -> GuardDecision:
        items = _texts([content])
        return self._call(
            "managed_guard", lambda: self._gateway_guard(items, target, destination, batch=False)
        )

    def managed_guard_batch(
        self, texts: list[str], *, target: Target, destination: str | None = None
    ) -> list[GuardDecision]:
        items = _texts(texts)
        return self._call(
            "managed_guard_batch",
            lambda: self._gateway_guard(items, target, destination, batch=True),
        )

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

    async def adetect_batch(
        self, texts: list[str], *, entities: list[str] | None = None
    ) -> list[Detection]:
        return await asyncio.to_thread(self.detect_batch, texts, entities=entities)

    async def amask_batch(
        self,
        texts: list[str],
        strategy: Strategy | None = None,
        *,
        entities: list[str] | None = None,
    ) -> list[str]:
        return await asyncio.to_thread(self.mask_batch, texts, strategy, entities=entities)

    async def aguard_batch(
        self, texts: list[str], *, target: Target, destination: str | None = None
    ) -> list[GuardDecision]:
        return await asyncio.to_thread(
            self.guard_batch, texts, target=target, destination=destination
        )

    async def amanaged_guard(
        self, content: str, *, target: Target, destination: str | None = None
    ) -> GuardDecision:
        return await asyncio.to_thread(
            self.managed_guard, content, target=target, destination=destination
        )

    async def amanaged_guard_batch(
        self, texts: list[str], *, target: Target, destination: str | None = None
    ) -> list[GuardDecision]:
        return await asyncio.to_thread(
            self.managed_guard_batch, texts, target=target, destination=destination
        )

    def session(self, *, tenant_id: str, session_id: str, destinations: set[str], ttl: float = 900):
        from .session import Session

        return Session(self, tenant_id, session_id, destinations, ttl)
