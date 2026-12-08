"""Domain-agnostic query-term hint matching and deterministic result ranking."""

from __future__ import annotations

import re

from agent_sra.core.factors import canonicalize_key, normalize_text
from agent_sra.core.models import Entity, Hint, HintStrength

_STRENGTH_RANK: dict[HintStrength, int] = {"strong": 3, "medium": 2, "weak": 1}


def _find_literal_span(raw_text: str, term: str) -> str | None:
    """Find term by word boundary in raw_text (case-insensitive) and return exact literal span."""
    cleaned = term.strip()
    if not raw_text or not cleaned:
        return None
    # Match flexible internal whitespace while returning the exact raw substring.
    escaped_parts = [re.escape(part) for part in cleaned.split()]
    pattern = r"(?<!\w)" + r"\s+".join(escaped_parts) + r"(?!\w)"
    m = re.search(pattern, raw_text, flags=re.IGNORECASE)
    if m:
        return m.group(0)
    return None


def match_query_hints(
    entity: Entity,
    *,
    terms: list[str],
    attr_filters: list[tuple[str, str]] | None = None,
) -> list[Hint]:
    """Attach literal-span match hints for search terms and --attr filters."""
    hints: list[Hint] = []
    seen: set[tuple[str, str, str]] = set()
    unique_terms = [t.strip() for t in dict.fromkeys(terms) if t.strip()]

    def _add(label: str, field: str, span: str, method: str, strength: HintStrength) -> None:
        key = (label.lower(), field, span)
        if key not in seen:
            seen.add(key)
            hints.append(
                Hint(
                    kind="match",
                    label=label,
                    field=field,
                    span=span,
                    method=method,
                    strength=strength,
                )
            )

    # 1. BioSample / SRA Sample attributes -> strong match.
    attributes = entity.structured.get("attributes")
    if isinstance(attributes, list):
        for attr in attributes:
            a_key = str(attr.get("key") or "")
            val_raw = str(attr.get("value_raw") or "")
            if not val_raw:
                continue
            for fk, fv in attr_filters or []:
                if canonicalize_key(fk) == a_key:
                    span = _find_literal_span(val_raw, fv)
                    if span:
                        _add(f"{a_key}={fv}", f"attributes.{a_key}", span, "exact_key", "strong")
            for term in unique_terms:
                span = _find_literal_span(val_raw, term)
                if span:
                    _add(term, f"attributes.{a_key}", span, "exact_key", "strong")

    # 2. Free text fields -> medium on sample/experiment, weak on project/study.
    text_strength: HintStrength = (
        "medium" if entity.type in ("biosample", "sra_sample", "experiment") else "weak"
    )
    all_terms = list(unique_terms) + [fv for _, fv in (attr_filters or [])]
    for field_name in ("title", "name", "description", "abstract", "design_description"):
        raw_val = str(entity.text.get(field_name) or "")
        if not raw_val:
            continue
        for term in dict.fromkeys(t.strip() for t in all_terms if t.strip()):
            span = _find_literal_span(raw_val, term)
            if span:
                _add(term, f"text.{field_name}", span, "exact_term", text_strength)

    return hints


def filter_by_hint_strength(
    entities: list[Entity], min_strength: HintStrength | None
) -> list[Entity]:
    """Explicit opt-in filter (--require-hint); never applied unless requested."""
    if min_strength is None:
        return entities
    threshold = _STRENGTH_RANK[min_strength]
    return [
        e
        for e in entities
        if any(h.kind == "match" and _STRENGTH_RANK[h.strength] >= threshold for h in e.hints)
    ]


def rank_entities(entities: list[Entity]) -> list[Entity]:
    """Deterministically rank by match hint strength/count, then accession."""

    def _score(e: Entity) -> tuple[int, int, int, str]:
        strong = sum(1 for h in e.hints if h.kind == "match" and h.strength == "strong")
        medium = sum(1 for h in e.hints if h.kind == "match" and h.strength == "medium")
        weak = sum(1 for h in e.hints if h.kind == "match" and h.strength == "weak")
        return (-strong, -medium, -weak, normalize_text(e.accession))

    return sorted(entities, key=_score)


def verify_quote(quote: str, entities: list[Entity]) -> bool:
    """Validate --quote against entity text/attributes (whitespace-normalized, case-insensitive)."""
    needle = normalize_text(quote)
    if not needle:
        return False
    for ent in entities:
        for val in ent.text.values():
            if isinstance(val, str) and needle in normalize_text(val):
                return True
        attrs = ent.structured.get("attributes")
        if isinstance(attrs, list):
            for attr in attrs:
                for k in ("value_raw", "key_raw"):
                    raw_v = str(attr.get(k) or "")
                    if raw_v and needle in normalize_text(raw_v):
                        return True
                pair = f"{attr.get('key_raw', '')}={attr.get('value_raw', '')}"
                if needle in normalize_text(pair):
                    return True
    return False
