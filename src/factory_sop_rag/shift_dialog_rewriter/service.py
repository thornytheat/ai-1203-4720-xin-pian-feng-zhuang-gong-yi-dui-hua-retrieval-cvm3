from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Sequence

from factory_sop_rag.shift_dialog_rewriter.contracts import (
    DialogTurn,
    EntitySpan,
    NormalizedProjection,
    RewrittenShiftQuery,
    TokenOffset,
)

_VARIATION_SELECTORS = {"\ufe0e", "\ufe0f", "\u200d"}

_DOC_ID_RE = re.compile(r"(?<![A-Za-z0-9])SOP-[A-Z]{2,4}-\d{2,4}(?:#R\d+)?", re.IGNORECASE)
_ECN_ID_RE = re.compile(r"(?<![A-Za-z0-9])ECN-\d{4}-\d{3,4}", re.IGNORECASE)
_LINE_ID_RE = re.compile(r"(?<![A-Za-z0-9])(?:LINE-)?(WB|DA|MD|RF|FT|BGA)\d{2}(?![A-Za-z0-9])", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_#-]*|[\u4e00-\u9fff]{1,6}")

_COREF_TRIGGERS = (
    "它",
    "该机台",
    "这台机",
    "这个工站",
    "该工站",
    "那份作业书",
    "这份作业书",
    "上条规程",
    "前面那个",
    "刚才那个",
)

_STATION_KEYWORDS: dict[str, tuple[str, ...]] = {
    "WB": ("引线键合", "金丝", "铜丝", "球焊", "楔焊", "劈刀", "wire bond", "wb"),
    "DA": ("装片", "固晶", "银胶", "die attach", "da"),
    "MD": ("塑封", "模塑料", "后固化", "emc", "mold", "md"),
    "RF": ("回流焊", "回流炉", "峰值温度", "液相", "氮气", "reflow", "rf"),
    "BGA": ("植球", "焊球", "助焊剂", "bga", "ball attach"),
    "FT": ("终测", "分选", "final test", "ft"),
}

_FAULT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "NSOP": ("虚焊", "不粘焊盘", "nsop", "non-stick"),
    "VOID": ("空洞", "气孔", "void", "焊球空洞"),
    "DELAMINATION": ("分层", "脱层", "delamination"),
    "CRATERING": ("弹坑", "焊盘起翘", "cratering"),
    "OXIDATION": ("氧化", "含氧量", "oxidation"),
}

_DOMAIN_TERM_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "引线键合": ("WB", "球焊", "超声功率"),
    "虚焊": ("NSOP", "焊盘", "推拉力"),
    "nsop": ("虚焊", "球焊", "推力"),
    "回流焊": ("RF", "峰值温度", "氮气含氧量"),
    "空洞": ("void", "气孔", "X-Ray"),
    "void": ("空洞", "气孔", "助焊剂"),
    "分层": ("delamination", "后固化", "模塑料"),
    "超声功率": ("mW", "键合压力", "预热温度"),
    "首件": ("推拉力", "放行", "抽检"),
}


def build_nfkc_projection(raw_text: str) -> NormalizedProjection:
    """Build exact character-interval mapping from NFKC-normalized text back to raw_text."""
    clusters: list[tuple[int, int, str]] = []
    length = len(raw_text)
    cursor = 0
    while cursor < length:
        start = cursor
        cursor += 1
        while cursor < length and (
            unicodedata.combining(raw_text[cursor]) > 0
            or raw_text[cursor] in _VARIATION_SELECTORS
            or (cursor > start and raw_text[cursor - 1] == "\u200d")
        ):
            cursor += 1
        clusters.append((start, cursor, raw_text[start:cursor]))

    normalized_chars: list[str] = []
    char_ranges: list[tuple[int, int]] = []
    for orig_start, orig_end, cluster_text in clusters:
        normalized_piece = unicodedata.normalize("NFKC", cluster_text)
        for norm_char in normalized_piece:
            normalized_chars.append(norm_char)
            char_ranges.append((orig_start, orig_end))

    return NormalizedProjection(
        raw_text=raw_text,
        normalized_text="".join(normalized_chars),
        char_ranges=tuple(char_ranges),
    )


class ShiftDialogRewriterService:
    """Resolve multi-turn fab shift coreferences while preserving exact raw character offsets."""

    def tokenize_with_offsets(self, raw_text: str) -> tuple[NormalizedProjection, list[TokenOffset]]:
        projection = build_nfkc_projection(raw_text)
        tokens: list[TokenOffset] = []
        for match in _TOKEN_RE.finditer(projection.normalized_text):
            norm_token = match.group(0).lower()
            orig_start, orig_end = projection.project_span(match.start(), match.end())
            surface = raw_text[orig_start:orig_end]
            tokens.append(
                TokenOffset(
                    normalized_token=norm_token,
                    surface_text=surface,
                    start=orig_start,
                    end=orig_end,
                )
            )
        return projection, tokens

    def extract_entities(
        self,
        raw_text: str,
        source_turn_index: int = -1,
    ) -> tuple[NormalizedProjection, list[EntitySpan]]:
        projection = build_nfkc_projection(raw_text)
        norm_text = projection.normalized_text
        norm_lower = norm_text.lower()
        spans: list[EntitySpan] = []
        seen_keys: set[tuple[str, int, int]] = set()

        def add_span(entity_type: str, canonical: str, norm_start: int, norm_end: int) -> None:
            orig_start, orig_end = projection.project_span(norm_start, norm_end)
            dedup_key = (entity_type, orig_start, orig_end)
            if dedup_key in seen_keys or orig_end <= orig_start:
                return
            seen_keys.add(dedup_key)
            spans.append(
                EntitySpan(
                    entity_type=entity_type,
                    canonical_value=canonical,
                    surface_text=raw_text[orig_start:orig_end],
                    start=orig_start,
                    end=orig_end,
                    source_turn_index=source_turn_index,
                )
            )

        for match in _DOC_ID_RE.finditer(norm_text):
            base_doc = match.group(0).upper().split("#", 1)[0]
            add_span("SOP_DOC", base_doc, match.start(), match.end())

        for match in _ECN_ID_RE.finditer(norm_text):
            add_span("ECN_ID", match.group(0).upper(), match.start(), match.end())

        for match in _LINE_ID_RE.finditer(norm_text):
            raw_val = match.group(0).upper()
            canonical_line = raw_val if raw_val.startswith("LINE-") else f"LINE-{raw_val}"
            station_code = match.group(1).upper()
            add_span("FAB_LINE", canonical_line, match.start(), match.end())
            add_span("STATION", station_code, match.start(), match.end())

        for station_code, aliases in _STATION_KEYWORDS.items():
            for alias in aliases:
                alias_lower = alias.lower()
                if alias_lower.isascii() and len(alias_lower) <= 2:
                    pattern = re.compile(rf"(?<![a-z0-9]){re.escape(alias_lower)}(?![a-z0-9])")
                else:
                    pattern = re.compile(re.escape(alias_lower))
                for match in pattern.finditer(norm_lower):
                    add_span("STATION", station_code, match.start(), match.end())

        for fault_code, aliases in _FAULT_SYNONYMS.items():
            for alias in aliases:
                pattern = re.compile(re.escape(alias.lower()))
                for match in pattern.finditer(norm_lower):
                    add_span("FAULT", fault_code, match.start(), match.end())

        spans.sort(key=lambda item: (item.start, item.end, item.entity_type))
        return projection, spans

    def rewrite(
        self,
        current_utterance: str,
        history: Sequence[DialogTurn | dict[str, str]] = (),
        fallback_fab_line: str | None = None,
    ) -> RewrittenShiftQuery:
        normalized_history = [
            item if isinstance(item, DialogTurn) else DialogTurn(
                role=str(item.get("role", "user")),
                text=str(item.get("text", "")),
            )
            for item in history
        ]
        current_proj, current_tokens = self.tokenize_with_offsets(current_utterance)
        _, current_spans = self.extract_entities(current_utterance, source_turn_index=-1)

        stations: list[str] = []
        fab_lines: list[str] = []
        doc_ids: list[str] = []
        faults: list[str] = []

        def collect_from_spans(span_list: Sequence[EntitySpan]) -> None:
            for span in span_list:
                if span.entity_type == "STATION" and span.canonical_value not in stations:
                    stations.append(span.canonical_value)
                elif span.entity_type == "FAB_LINE" and span.canonical_value not in fab_lines:
                    fab_lines.append(span.canonical_value)
                elif span.entity_type == "SOP_DOC" and span.canonical_value not in doc_ids:
                    doc_ids.append(span.canonical_value)
                elif span.entity_type == "FAULT" and span.canonical_value not in faults:
                    faults.append(span.canonical_value)

        collect_from_spans(current_spans)

        has_coref_pronoun = any(
            trigger in current_proj.normalized_text for trigger in _COREF_TRIGGERS
        )
        resolved_notes: list[str] = []

        if normalized_history and (has_coref_pronoun or not (stations or doc_ids or faults)):
            history_entities_by_turn: list[tuple[int, list[EntitySpan]]] = []
            for turn_idx in range(len(normalized_history) - 1, -1, -1):
                turn = normalized_history[turn_idx]
                _, turn_spans = self.extract_entities(turn.text, source_turn_index=turn_idx)
                if turn_spans:
                    history_entities_by_turn.append((turn_idx, turn_spans))
            for turn_idx, turn_spans in history_entities_by_turn:
                for span in turn_spans:
                    if span.entity_type == "SOP_DOC" and span.canonical_value not in doc_ids:
                        doc_ids.append(span.canonical_value)
                        resolved_notes.append(f"turn[{turn_idx}]:SOP_DOC->{span.canonical_value}")
                    elif span.entity_type == "FAB_LINE" and span.canonical_value not in fab_lines:
                        fab_lines.append(span.canonical_value)
                        resolved_notes.append(f"turn[{turn_idx}]:FAB_LINE->{span.canonical_value}")
                    elif span.entity_type == "STATION" and span.canonical_value not in stations:
                        stations.append(span.canonical_value)
                        resolved_notes.append(f"turn[{turn_idx}]:STATION->{span.canonical_value}")
                    elif span.entity_type == "FAULT" and span.canonical_value not in faults:
                        faults.append(span.canonical_value)
                        resolved_notes.append(f"turn[{turn_idx}]:FAULT->{span.canonical_value}")

        if fallback_fab_line and not fab_lines:
            cleaned_line = fallback_fab_line.strip().upper()
            if cleaned_line:
                fab_lines.append(cleaned_line)

        expanded_terms: list[str] = []
        lower_norm = current_proj.normalized_text.lower()
        for keyword, expansions in _DOMAIN_TERM_EXPANSIONS.items():
            if keyword in lower_norm:
                for term in expansions:
                    if term not in expanded_terms:
                        expanded_terms.append(term)
        for fault_code in faults:
            if fault_code not in expanded_terms:
                expanded_terms.append(fault_code)

        context_parts: list[str] = []
        if fab_lines:
            context_parts.append(" ".join(fab_lines))
        if stations:
            context_parts.append(" ".join(stations))
        if doc_ids:
            context_parts.append(" ".join(doc_ids))
        if faults:
            context_parts.append(" ".join(faults))

        rewritten_parts = [current_proj.normalized_text.strip()]
        if context_parts:
            rewritten_parts.append(" ".join(context_parts))
        if expanded_terms:
            rewritten_parts.append(" ".join(expanded_terms))
        rewritten_query = " ".join(part for part in rewritten_parts if part).strip()

        fingerprint_seed = "|".join(
            [
                rewritten_query.lower(),
                ",".join(sorted(stations)),
                ",".join(sorted(fab_lines)),
                ",".join(sorted(doc_ids)),
                ",".join(sorted(faults)),
            ]
        )
        query_fingerprint = hashlib.sha256(fingerprint_seed.encode("utf-8")).hexdigest()[:16]

        return RewrittenShiftQuery(
            original_utterance=current_utterance,
            normalized_utterance=current_proj.normalized_text,
            rewritten_query=rewritten_query,
            resolved_coreferences=tuple(resolved_notes),
            inferred_stations=tuple(stations),
            inferred_fab_lines=tuple(fab_lines),
            inferred_doc_ids=tuple(doc_ids),
            inferred_faults=tuple(faults),
            expanded_terms=tuple(expanded_terms),
            tokens=tuple(current_tokens),
            entity_spans=tuple(current_spans),
            query_fingerprint=query_fingerprint,
        )
