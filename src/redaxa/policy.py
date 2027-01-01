"""Decisions apply to one complete string at a time."""

from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field

Strategy = Literal["label", "numbered", "redact"]
Target = Literal[
    "agent.input",
    "agent.output",
    "model.input",
    "model.output",
    "tool.input",
    "tool.output",
    "memory.read",
    "memory.write",
    "retrieval.output",
    "vectorstore.write",
    "subagent.input",
    "telemetry",
    "document",
]
Action = Literal["allow", "detect", "mask", "redact", "block", "drop"]


class RedaxaError(Exception):
    """A service or protocol failure, without the original content."""


class PrivacyViolation(RedaxaError):
    """A protected operation cannot continue."""


class Entity(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, hide_input_in_errors=True)
    label: str = Field(min_length=1)
    original_label: str | None = None
    start: int = Field(ge=0)
    end: int = Field(gt=0)
    value: str = Field(repr=False)
    source: str
    confidence: float | None = Field(default=None, ge=0, le=1)


class Detection(BaseModel):
    entities: list[Entity]


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(min_length=1)
    targets: tuple[Target, ...] = Field(min_length=1)
    destinations: tuple[str, ...] | Literal["*"] = "*"
    entities: tuple[str, ...] | Literal["*"] = "*"
    action: Action
    strategy: Strategy = "label"


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    version: Literal[1] = 1
    policies: tuple[Rule, ...] = ()

    @classmethod
    def load(cls, path: str | Path) -> Self:
        return cls.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))


@dataclass(frozen=True)
class GuardDecision:
    action: Action
    content: str | None = field(repr=False)
    entity_counts: dict[str, int]
    policy_name: str
    reason_code: str | None = None
    policy_revision: str | None = None

    @property
    def blocked(self) -> bool:
        return self.content is None

    @property
    def findings_count(self) -> int:
        return sum(self.entity_counts.values())

    def require(self) -> str:
        if self.content is None:
            raise PrivacyViolation(self.reason_code)
        return self.content


def regions(entities: list[Entity]) -> Iterator[tuple[int, int, Entity, list[Entity]]]:
    """Match Recognizer's widest-member rule for intersecting (not adjacent) spans."""
    ordered = sorted(entities, key=lambda e: (e.start, -e.end, e.source != "regex", e.label))
    i = 0
    while i < len(ordered):
        first = i
        winner = ordered[i]
        start, end = winner.start, winner.end
        i += 1
        while i < len(ordered) and ordered[i].start < end:
            other = ordered[i]
            end = max(end, other.end)
            if other.end - other.start > winner.end - winner.start:
                winner = other
            i += 1
        yield start, end, winner, ordered[first:i]


def replace_regions(
    text: str, entities: list[Entity], replace: Callable[[Entity, str], str]
) -> str:
    chunks = []
    cursor = 0
    for start, end, winner, _ in regions(entities):
        chunks.extend((text[cursor:start], replace(winner, text[start:end])))
        cursor = end
    return "".join([*chunks, text[cursor:]])


def decide(
    policy: Policy, text: str, entities: list[Entity], target: Target, destination: str | None
) -> GuardDecision:
    counts = dict(Counter(e.label for e in entities))
    rules = [
        r
        for r in policy.policies
        if target in r.targets and (r.destinations == "*" or destination in r.destinations)
    ]
    fallback = Rule(
        name="default", targets=(target,), action="redact" if target == "telemetry" else "mask"
    )
    selected = {}
    # First match per finding. A denial applies to the whole message.
    for e in entities:
        r = next((r for r in rules if r.entities == "*" or e.label in r.entities), fallback)
        if r.action in ("block", "drop"):
            return GuardDecision(r.action, None, counts, r.name, "policy_denied")
        selected[e] = r

    numbers = defaultdict(dict)

    def replacement(e, value):
        rule = selected[e]
        if rule.action == "redact" or rule.strategy == "redact":
            return "[REDACTED]"
        if rule.strategy == "numbered":
            values = numbers[e.label]
            return f"[{e.label}_{values.setdefault(value, len(values) + 1)}]"
        return f"[{e.label}]"

    protected = [e for e, r in selected.items() if r.action in ("redact", "mask")]
    # Never label a region containing a redaction-only finding.
    for _, _, winner, members in regions(protected):
        if any(selected[e].action == "redact" or selected[e].strategy == "redact" for e in members):
            selected[winner] = selected[winner].model_copy(update={"action": "redact"})
    output = replace_regions(text, protected, replacement)
    priority = ["allow", "detect", "mask", "redact"]
    strongest = max(selected.values(), key=lambda r: priority.index(r.action), default=None)
    return GuardDecision(
        strongest.action if strongest else "allow",
        output,
        counts,
        strongest.name if strongest else "default",
    )
