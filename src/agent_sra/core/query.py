"""Domain-agnostic search filter model and NCBI Entrez query builder."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from agent_sra.sources.entrez import UsageError

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class SearchParams:
    species: str | None = None
    taxid: int | None = None
    no_descendants: bool = False
    keywords: tuple[str, ...] = field(default_factory=tuple)
    any_keyword: bool = False
    any_terms: tuple[tuple[str, ...], ...] = field(default_factory=tuple)
    excludes: tuple[str, ...] = field(default_factory=tuple)
    attrs: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    strategy: str | None = None
    library_source: str | None = None
    selection: str | None = None
    platform: str | None = None
    layout: str | None = None
    since: str | None = None
    until: str | None = None
    min_bases: int | None = None
    min_runs: int | None = None
    raw_query: str | None = None

    @property
    def has_sra_filters(self) -> bool:
        return any(
            v is not None
            for v in (
                self.strategy,
                self.library_source,
                self.selection,
                self.platform,
                self.layout,
                self.min_bases,
                self.min_runs,
            )
        )

    @property
    def all_search_terms(self) -> list[str]:
        terms: list[str] = list(self.keywords)
        for group in self.any_terms:
            terms.extend(group)
        return [t for t in terms if t.strip()]


def parse_attr_filters(raw_attrs: list[str]) -> tuple[tuple[str, str], ...]:
    parsed: list[tuple[str, str]] = []
    for item in raw_attrs:
        if "=" not in item:
            raise UsageError(
                f"Invalid --attr value '{item}' (expected KEY=VALUE).",
                "Example: --attr tissue=liver",
            )
        k, v = item.split("=", 1)
        if not k.strip() or not v.strip():
            raise UsageError(
                f"Invalid --attr value '{item}' (empty key or value).",
                "Example: --attr tissue=liver",
            )
        parsed.append((k.strip(), v.strip()))
    return tuple(parsed)


def parse_any_terms(raw_groups: list[str]) -> tuple[tuple[str, ...], ...]:
    groups: list[tuple[str, ...]] = []
    for raw in raw_groups:
        parts = tuple(p.strip() for p in raw.split(",") if p.strip())
        if parts:
            groups.append(parts)
    return tuple(groups)


def validate_date(raw: str | None, flag: str) -> str | None:
    if raw is None:
        return None
    val = raw.strip()
    if not _DATE_RE.match(val):
        raise UsageError(
            f"Invalid {flag} date '{raw}' (expected YYYY-MM-DD).",
            f"Example: {flag} 2024-01-01",
        )
    return val


def _quote(term: str) -> str:
    clean = term.replace('"', "").strip()
    return f'"{clean}"' if " " in clean else clean


def build_entrez_query(params: SearchParams, *, db: str, resolved_taxid: int | None = None) -> str:
    """Build an NCBI Entrez query string tailored to db (bioproject, biosample, or sra)."""
    if params.raw_query:
        return params.raw_query.strip()

    clauses: list[str] = []

    tid = resolved_taxid if resolved_taxid is not None else params.taxid
    if tid is not None:
        qual = "Organism:noexp" if params.no_descendants else "Organism:exp"
        clauses.append(f"txid{tid}[{qual}]")
    elif params.species:
        qual = "Organism:noexp" if params.no_descendants else "Organism:exp"
        clauses.append(f"{_quote(params.species)}[{qual}]")

    if params.keywords:
        kw_bits = [f"{_quote(k)}[All Fields]" for k in params.keywords if k.strip()]
        if kw_bits:
            joiner = " OR " if params.any_keyword else " AND "
            clauses.append(f"({joiner.join(kw_bits)})" if len(kw_bits) > 1 else kw_bits[0])

    for group in params.any_terms:
        bits = [f"{_quote(t)}[All Fields]" for t in group if t.strip()]
        if bits:
            clauses.append(f"({' OR '.join(bits)})" if len(bits) > 1 else bits[0])

    for _k, v in params.attrs:
        clauses.append(f"{_quote(v)}[All Fields]")

    # Technical filters only exist on the SRA database.
    if db == "sra":
        if params.strategy:
            clauses.append(f"{_quote(params.strategy)}[Strategy]")
        if params.library_source:
            clauses.append(f"{_quote(params.library_source)}[Source]")
        if params.selection:
            clauses.append(f"{_quote(params.selection)}[Selection]")
        if params.platform:
            clauses.append(f"{_quote(params.platform)}[Platform]")
        if params.layout:
            clauses.append(f"{_quote(params.layout.upper())}[Layout]")

    if params.since or params.until:
        start = params.since.replace("-", "/") if params.since else "1900/01/01"
        end = params.until.replace("-", "/") if params.until else "3000/12/31"
        date_field = "PDAT" if db == "sra" else "Publication Date"
        clauses.append(f'("{start}"[{date_field}] : "{end}"[{date_field}])')

    if not clauses:
        raise UsageError(
            "Search requires at least one filter (e.g., --species, -k, --any-term, --strategy, or --raw-query).",
            "Example: agent-sra search projects --species 'Mus musculus' -k liver --strategy RNA-Seq",
        )

    expr = " AND ".join(clauses)
    for ex in params.excludes:
        if ex.strip():
            expr = f"({expr}) NOT {_quote(ex)}[All Fields]"
    return expr
