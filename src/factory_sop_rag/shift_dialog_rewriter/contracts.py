from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DialogTurn:
    role: str
    text: str

    def to_dict(self) -> dict[str, str]:
        return {"role": self.role, "text": self.text}


@dataclass(frozen=True)
class TokenOffset:
    normalized_token: str
    surface_text: str
    start: int
    end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "normalized_token": self.normalized_token,
            "surface_text": self.surface_text,
            "start": self.start,
            "end": self.end,
        }


@dataclass(frozen=True)
class EntitySpan:
    entity_type: str
    canonical_value: str
    surface_text: str
    start: int
    end: int
    source_turn_index: int = -1

    def to_dict(self) -> dict[str, Any]:
        return {
            "entity_type": self.entity_type,
            "canonical_value": self.canonical_value,
            "surface_text": self.surface_text,
            "start": self.start,
            "end": self.end,
            "source_turn_index": self.source_turn_index,
        }


@dataclass(frozen=True)
class NormalizedProjection:
    raw_text: str
    normalized_text: str
    char_ranges: tuple[tuple[int, int], ...]

    def project_span(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        if not self.char_ranges or norm_start >= norm_end:
            return (0, 0)
        clamped_start = max(0, min(norm_start, len(self.char_ranges) - 1))
        clamped_end = max(clamped_start, min(norm_end - 1, len(self.char_ranges) - 1))
        return (self.char_ranges[clamped_start][0], self.char_ranges[clamped_end][1])


@dataclass(frozen=True)
class RewrittenShiftQuery:
    original_utterance: str
    normalized_utterance: str
    rewritten_query: str
    resolved_coreferences: tuple[str, ...] = field(default_factory=tuple)
    inferred_stations: tuple[str, ...] = field(default_factory=tuple)
    inferred_fab_lines: tuple[str, ...] = field(default_factory=tuple)
    inferred_doc_ids: tuple[str, ...] = field(default_factory=tuple)
    inferred_faults: tuple[str, ...] = field(default_factory=tuple)
    expanded_terms: tuple[str, ...] = field(default_factory=tuple)
    tokens: tuple[TokenOffset, ...] = field(default_factory=tuple)
    entity_spans: tuple[EntitySpan, ...] = field(default_factory=tuple)
    query_fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "original_utterance": self.original_utterance,
            "normalized_utterance": self.normalized_utterance,
            "rewritten_query": self.rewritten_query,
            "resolved_coreferences": list(self.resolved_coreferences),
            "inferred_stations": list(self.inferred_stations),
            "inferred_fab_lines": list(self.inferred_fab_lines),
            "inferred_doc_ids": list(self.inferred_doc_ids),
            "inferred_faults": list(self.inferred_faults),
            "expanded_terms": list(self.expanded_terms),
            "tokens": [item.to_dict() for item in self.tokens],
            "entity_spans": [item.to_dict() for item in self.entity_spans],
            "query_fingerprint": self.query_fingerprint,
        }
