"""CLI entry point for agent-sra (agent-first contract, deterministic output, clean exit codes)."""

from __future__ import annotations

import importlib.resources
import json
import signal
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import typer

from agent_sra import SCHEMA_VERSION, __version__
from agent_sra.accessions import parse_accession
from agent_sra.config import VALID_FORMATS, Config, load_config, resolve_format
from agent_sra.core.hints import verify_quote
from agent_sra.core.models import (
    Annotation,
    AnnotationScope,
    Entity,
    Envelope,
    HintStrength,
    Meta,
    Verdict,
    make_query_id,
)
from agent_sra.core.query import (
    SearchParams,
    parse_any_terms,
    parse_attr_filters,
    validate_date,
)
from agent_sra.render.brief import (
    render_entity_brief,
    render_project_brief,
    render_search_brief,
)
from agent_sra.render.formats import (
    render_annotations_table,
    render_annotations_tsv,
    render_error_json,
    render_factors_markdown,
    render_ids,
    render_json,
    render_table,
    render_tsv,
)
from agent_sra.sources.entrez import AgentSraError, EntrezClient, UsageError
from agent_sra.sources.resolve import (
    SearchTarget,
    fetch_entity,
    fetch_project_bundle,
    fetch_samples,
    fetch_sra_children,
    search_entities,
)
from agent_sra.storage.sqlite import CacheDB

app = typer.Typer(
    name="agent-sra",
    help="Agent-first, domain-agnostic CLI for NCBI BioProject, BioSample, and SRA metadata.",
    add_completion=False,
    no_args_is_help=True,
)
config_app = typer.Typer(help="Inspect configuration and NCBI credentials.", no_args_is_help=True)
cache_app = typer.Typer(help="Inspect or clear the local SQLite cache.", no_args_is_help=True)
app.add_typer(config_app, name="config")
app.add_typer(cache_app, name="cache")


# Injectable client factory for offline tests.
def _default_client_factory(cfg: Config, db: CacheDB) -> EntrezClient:
    return EntrezClient(cfg, db)


_client_factory: Callable[[Config, CacheDB], EntrezClient] = _default_client_factory


def _now_iso() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _emit_error(err: AgentSraError, *, json_mode: bool) -> None:
    if json_mode:
        sys.stderr.write(render_error_json(err.code, err.message, err.hint) + "\n")
    else:
        sys.stderr.write(f"Error [{err.code}]: {err.message}\nHint: {err.hint}\n")
    raise typer.Exit(code=err.exit_code)


def _choose_format(
    fmt: str | None,
    cfg: Config,
    *,
    command_default: str | None = None,
    allowed: frozenset[str] = VALID_FORMATS,
) -> str:
    chosen = resolve_format(
        fmt, cfg.default_format, command_default=command_default, is_tty=sys.stdout.isatty()
    )
    if chosen not in allowed:
        raise UsageError(
            f"Unsupported format '{chosen}'.",
            f"Choose one of: {', '.join(sorted(allowed))}.",
        )
    return chosen


def _parse_fields(fields: str | None) -> list[str] | None:
    if not fields:
        return None
    return [f.strip() for f in fields.split(",") if f.strip()]


def _envelope(
    query: dict[str, Any],
    results: list[Entity],
    *,
    warnings: list[str] | None = None,
    total: int | None = None,
    explain: list[dict[str, Any]] | None = None,
) -> Envelope:
    fetched = results[0].provenance.fetched_at if results else _now_iso()
    return Envelope(
        meta=Meta(
            query=query,
            query_id=make_query_id(query),
            fetched_at=fetched,
            total=len(results) if total is None else total,
            returned=len(results),
            explain=explain,
        ),
        results=results,
        warnings=warnings or [],
    )


def _emit_entities(
    entities: list[Entity],
    *,
    fmt: str,
    query: dict[str, Any],
    fields: list[str] | None,
    max_chars: int | None,
    include_hints: bool,
    warnings: list[str] | None = None,
    total: int | None = None,
    explain: list[dict[str, Any]] | None = None,
) -> None:
    if fmt == "json":
        env = _envelope(query, entities, warnings=warnings, total=total, explain=explain)
        sys.stdout.write(
            render_json(env, fields=fields, max_chars=max_chars, include_hints=include_hints)
        )
    elif fmt == "tsv":
        sys.stdout.write(render_tsv(entities, fields=fields))
    elif fmt == "ids":
        sys.stdout.write(render_ids(entities))
    elif fmt == "brief":
        chunks = [render_entity_brief(e, max_chars=max_chars or 6000) for e in entities]
        sys.stdout.write("\n---\n\n".join(chunks))
    else:
        sys.stdout.write(render_table(entities))


@app.command("version")
def version_cmd(
    fmt: Annotated[
        str | None, typer.Option("--format", "-f", help="Output format (json, table).")
    ] = None,
) -> None:
    """Print tool and schema versions."""
    cfg = load_config()
    chosen = resolve_format(fmt, cfg.default_format, is_tty=sys.stdout.isatty())
    info = {"tool": "agent-sra", "version": __version__, "schema_version": SCHEMA_VERSION}
    if chosen == "json":
        sys.stdout.write(json.dumps(info, indent=2) + "\n")
    else:
        sys.stdout.write(f"agent-sra {__version__} (schema {SCHEMA_VERSION})\n")


@config_app.command("check")
def config_check(
    fmt: Annotated[
        str | None, typer.Option("--format", "-f", help="Output format (json, table).")
    ] = None,
) -> None:
    """Verify NCBI_EMAIL, NCBI_API_KEY, rate limit, and SQLite cache path."""
    cfg = load_config()
    chosen = resolve_format(fmt, cfg.default_format, is_tty=sys.stdout.isatty())
    warnings: list[str] = []
    if not cfg.email:
        warnings.append(
            "NCBI_EMAIL is not set; NCBI recommends identifying requests with an email."
        )
    if not cfg.api_key:
        warnings.append("NCBI_API_KEY is not set; rate limit is 3 req/s (set key for 10 req/s).")
    data = {
        "email_set": bool(cfg.email),
        "email": cfg.email,
        "api_key_set": bool(cfg.api_key),
        "rate_limit_rps": cfg.rate_limit_rps,
        "cache_path": str(cfg.cache_path),
        "default_format": cfg.default_format,
        "warnings": warnings,
    }
    if chosen == "json":
        sys.stdout.write(json.dumps(data, indent=2) + "\n")
    else:
        sys.stdout.write(
            f"email: {cfg.email or '(unset)'}\n"
            f"api_key: {'set' if cfg.api_key else '(unset)'} ({cfg.rate_limit_rps:.0f} req/s)\n"
            f"cache: {cfg.cache_path}\n"
            f"default_format: {cfg.default_format or '(auto: table on TTY, json on pipe)'}\n"
        )
        for w in warnings:
            sys.stdout.write(f"warning: {w}\n")


@cache_app.command("info")
def cache_info(
    fmt: Annotated[
        str | None, typer.Option("--format", "-f", help="Output format (json, table).")
    ] = None,
) -> None:
    """Show SQLite cache size and entry counts."""
    cfg = load_config()
    chosen = resolve_format(fmt, cfg.default_format, is_tty=sys.stdout.isatty())
    db = CacheDB(cfg.cache_path)
    try:
        stats = db.stats()
    finally:
        db.close()
    payload = {
        "path": stats.path,
        "entries": stats.entries,
        "expired": stats.expired,
        "size_bytes": stats.size_bytes,
    }
    if chosen == "json":
        sys.stdout.write(json.dumps(payload, indent=2) + "\n")
    else:
        sys.stdout.write(
            f"cache: {stats.path}\n"
            f"entries: {stats.entries} ({stats.expired} expired)\n"
            f"size: {stats.size_bytes} bytes\n"
        )


@cache_app.command("clear")
def cache_clear(
    fmt: Annotated[
        str | None, typer.Option("--format", "-f", help="Output format (json, table).")
    ] = None,
) -> None:
    """Clear all cached HTTP responses."""
    cfg = load_config()
    chosen = resolve_format(fmt, cfg.default_format, is_tty=sys.stdout.isatty())
    db = CacheDB(cfg.cache_path)
    try:
        removed = db.clear()
    finally:
        db.close()
    if chosen == "json":
        sys.stdout.write(json.dumps({"cleared_entries": removed}) + "\n")
    else:
        sys.stdout.write(f"Cleared {removed} cached entries.\n")


@app.command("get")
def get_cmd(
    accessions: Annotated[list[str], typer.Argument(help="One or more INSDC accessions.")],
    fmt: Annotated[str | None, typer.Option("--format", "-f")] = None,
    fields: Annotated[
        str | None, typer.Option("--fields", help="Comma-separated fields for json/tsv.")
    ] = None,
    max_chars: Annotated[
        int | None, typer.Option("--max-chars", help="Truncate text fields.")
    ] = None,
    no_hints: Annotated[bool, typer.Option("--no-hints")] = False,
    explain: Annotated[bool, typer.Option("--explain")] = False,
) -> None:
    """Fetch complete records for one or more BioProject, BioSample, or SRA accessions."""
    cfg = load_config()
    json_mode = (
        fmt or cfg.default_format or ("table" if sys.stdout.isatty() else "json")
    ) == "json"
    try:
        chosen = _choose_format(fmt, cfg)
        json_mode = chosen == "json"
        db = CacheDB(cfg.cache_path)
        try:
            with _client_factory(cfg, db) as client:
                results = [fetch_entity(client, acc) for acc in accessions]
                trace = client.trace if explain else None
            _attach_prior_verdicts(db, results)
        finally:
            db.close()
        _emit_entities(
            results,
            fmt=chosen,
            query={"command": "get", "accessions": accessions},
            fields=_parse_fields(fields),
            max_chars=max_chars,
            include_hints=not no_hints,
            explain=trace,
        )
    except AgentSraError as err:
        _emit_error(err, json_mode=json_mode)


@app.command("brief")
def brief_cmd(
    accession: Annotated[str, typer.Argument(help="BioProject (PRJNA...) or single accession.")],
    fmt: Annotated[str | None, typer.Option("--format", "-f")] = None,
    max_chars: Annotated[
        int, typer.Option("--max-chars", help="Character budget for brief.")
    ] = 6000,
    max_samples: Annotated[
        int, typer.Option("--max-samples", help="Cap BioSamples fetched.")
    ] = 500,
    no_hints: Annotated[bool, typer.Option("--no-hints")] = False,
    explain: Annotated[bool, typer.Option("--explain")] = False,
) -> None:
    """Render an agent-ready Markdown brief with factorized experimental attributes."""
    cfg = load_config()
    json_mode = (fmt or "brief") == "json"
    try:
        chosen = _choose_format(
            fmt, cfg, command_default="brief", allowed=frozenset({"brief", "json"})
        )
        json_mode = chosen == "json"
        parsed = parse_accession(accession)
        db = CacheDB(cfg.cache_path)
        try:
            with _client_factory(cfg, db) as client:
                if parsed.entity_type == "bioproject":
                    bundle = fetch_project_bundle(client, parsed.accession, max_samples=max_samples)
                    _attach_prior_verdicts(db, [bundle.project])
                    trace = client.trace if explain else None
                    if chosen == "json":
                        payload = {
                            "meta": Meta(
                                query={"command": "brief", "accession": parsed.accession},
                                query_id=make_query_id(
                                    {"command": "brief", "accession": parsed.accession}
                                ),
                                fetched_at=bundle.project.provenance.fetched_at,
                                total=1,
                                returned=1,
                                explain=trace,
                            ).model_dump(mode="json", exclude_none=True),
                            "project": bundle.project.model_dump(mode="json"),
                            "counts": {
                                "samples": bundle.total_samples_found,
                                "samples_loaded": len(bundle.samples),
                                "experiments": len(bundle.experiments),
                                "runs": len(bundle.runs),
                            },
                            "factors": bundle.analysis.model_dump(mode="json"),
                            "hints": []
                            if no_hints
                            else [h.model_dump(mode="json") for h in bundle.hints],
                            "warnings": bundle.warnings,
                        }
                        sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
                    else:
                        md = render_project_brief(
                            bundle.project,
                            studies=bundle.studies,
                            samples=bundle.samples,
                            experiments=bundle.experiments,
                            runs=bundle.runs,
                            analysis=bundle.analysis,
                            hints=bundle.hints,
                            total_samples_found=bundle.total_samples_found,
                            total_experiments_found=bundle.total_experiments_found,
                            max_chars=max_chars,
                            include_hints=not no_hints,
                        )
                        sys.stdout.write(md)
                        if explain and trace:
                            sys.stdout.write(
                                "\n## Explain\n```json\n" + json.dumps(trace, indent=2) + "\n```\n"
                            )
                    if bundle.partial:
                        raise typer.Exit(code=5)
                else:
                    entity = fetch_entity(client, parsed.accession)
                    _attach_prior_verdicts(db, [entity])
                    trace = client.trace if explain else None
                    if chosen == "json":
                        _emit_entities(
                            [entity],
                            fmt="json",
                            query={"command": "brief", "accession": parsed.accession},
                            fields=None,
                            max_chars=max_chars,
                            include_hints=not no_hints,
                            explain=trace,
                        )
                    else:
                        sys.stdout.write(render_entity_brief(entity, max_chars=max_chars))
        finally:
            db.close()
    except AgentSraError as err:
        _emit_error(err, json_mode=json_mode)


@app.command("factors")
def factors_cmd(
    accession: Annotated[str, typer.Argument(help="BioProject accession (PRJNA/PRJEB/PRJDB).")],
    fmt: Annotated[str | None, typer.Option("--format", "-f")] = None,
    max_samples: Annotated[int, typer.Option("--max-samples")] = 500,
    explain: Annotated[bool, typer.Option("--explain")] = False,
) -> None:
    """Factorize BioSample attributes into constants, experimental factors, and sample groups."""
    cfg = load_config()
    json_mode = (
        fmt or cfg.default_format or ("table" if sys.stdout.isatty() else "json")
    ) == "json"
    try:
        chosen = _choose_format(fmt, cfg, allowed=frozenset({"brief", "json", "table"}))
        json_mode = chosen == "json"
        parsed = parse_accession(accession)
        db = CacheDB(cfg.cache_path)
        try:
            with _client_factory(cfg, db) as client:
                bundle = fetch_project_bundle(client, parsed.accession, max_samples=max_samples)
                trace = client.trace if explain else None
        finally:
            db.close()

        if chosen == "json":
            payload = {
                "meta": Meta(
                    query={"command": "factors", "accession": parsed.accession},
                    query_id=make_query_id({"command": "factors", "accession": parsed.accession}),
                    fetched_at=bundle.project.provenance.fetched_at,
                    total=bundle.total_samples_found,
                    returned=len(bundle.samples),
                    explain=trace,
                ).model_dump(mode="json", exclude_none=True),
                "factors": bundle.analysis.model_dump(mode="json"),
                "warnings": bundle.warnings,
            }
            sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(render_factors_markdown(parsed.accession, bundle.analysis))
        if bundle.partial:
            raise typer.Exit(code=5)
    except AgentSraError as err:
        _emit_error(err, json_mode=json_mode)


@app.command("samples")
def samples_cmd(
    accession: Annotated[
        str, typer.Argument(help="BioProject, Study, Experiment, or Run accession.")
    ],
    fmt: Annotated[str | None, typer.Option("--format", "-f")] = None,
    fields: Annotated[str | None, typer.Option("--fields")] = None,
    max_samples: Annotated[int | None, typer.Option("--max-samples")] = None,
    max_chars: Annotated[int | None, typer.Option("--max-chars")] = None,
    no_hints: Annotated[bool, typer.Option("--no-hints")] = False,
    explain: Annotated[bool, typer.Option("--explain")] = False,
) -> None:
    """List BioSamples linked to an accession."""
    cfg = load_config()
    json_mode = (
        fmt or cfg.default_format or ("table" if sys.stdout.isatty() else "json")
    ) == "json"
    try:
        chosen = _choose_format(fmt, cfg)
        json_mode = chosen == "json"
        db = CacheDB(cfg.cache_path)
        try:
            with _client_factory(cfg, db) as client:
                samples, total_found = fetch_samples(client, accession, max_samples=max_samples)
                trace = client.trace if explain else None
        finally:
            db.close()
        warnings = (
            [f"Showing {len(samples)} of {total_found} BioSamples (capped by --max-samples)."]
            if total_found > len(samples)
            else []
        )
        _emit_entities(
            samples,
            fmt=chosen,
            query={"command": "samples", "accession": accession.strip().upper()},
            fields=_parse_fields(fields),
            max_chars=max_chars,
            include_hints=not no_hints,
            warnings=warnings,
            total=total_found,
            explain=trace,
        )
    except AgentSraError as err:
        _emit_error(err, json_mode=json_mode)


@app.command("experiments")
def experiments_cmd(
    accession: Annotated[
        str, typer.Argument(help="BioProject, BioSample, Study, or Run accession.")
    ],
    fmt: Annotated[str | None, typer.Option("--format", "-f")] = None,
    fields: Annotated[str | None, typer.Option("--fields")] = None,
    strategy: Annotated[str | None, typer.Option("--strategy")] = None,
    platform: Annotated[str | None, typer.Option("--platform")] = None,
    layout: Annotated[str | None, typer.Option("--layout")] = None,
    no_hints: Annotated[bool, typer.Option("--no-hints")] = False,
    explain: Annotated[bool, typer.Option("--explain")] = False,
) -> None:
    """List SRA Experiments linked to an accession."""
    cfg = load_config()
    json_mode = (
        fmt or cfg.default_format or ("table" if sys.stdout.isatty() else "json")
    ) == "json"
    try:
        chosen = _choose_format(fmt, cfg)
        json_mode = chosen == "json"
        db = CacheDB(cfg.cache_path)
        try:
            with _client_factory(cfg, db) as client:
                experiments, _runs, _uids, _total = fetch_sra_children(client, accession)
                trace = client.trace if explain else None
        finally:
            db.close()
        filtered = _filter_sra_entities(
            experiments, strategy=strategy, platform=platform, layout=layout
        )
        _emit_entities(
            filtered,
            fmt=chosen,
            query={"command": "experiments", "accession": accession.strip().upper()},
            fields=_parse_fields(fields),
            max_chars=None,
            include_hints=not no_hints,
            explain=trace,
        )
    except AgentSraError as err:
        _emit_error(err, json_mode=json_mode)


@app.command("runs")
def runs_cmd(
    accession: Annotated[
        str, typer.Argument(help="BioProject, BioSample, Study, or Experiment accession.")
    ],
    fmt: Annotated[str | None, typer.Option("--format", "-f")] = None,
    fields: Annotated[str | None, typer.Option("--fields")] = None,
    strategy: Annotated[str | None, typer.Option("--strategy")] = None,
    platform: Annotated[str | None, typer.Option("--platform")] = None,
    layout: Annotated[str | None, typer.Option("--layout")] = None,
    min_bases: Annotated[int | None, typer.Option("--min-bases")] = None,
    no_hints: Annotated[bool, typer.Option("--no-hints")] = False,
    explain: Annotated[bool, typer.Option("--explain")] = False,
) -> None:
    """List SRA Runs linked to an accession (use --format ids for prefetch --option-file)."""
    cfg = load_config()
    json_mode = (
        fmt or cfg.default_format or ("table" if sys.stdout.isatty() else "json")
    ) == "json"
    try:
        chosen = _choose_format(fmt, cfg)
        json_mode = chosen == "json"
        db = CacheDB(cfg.cache_path)
        try:
            with _client_factory(cfg, db) as client:
                _exps, runs, _uids, _total = fetch_sra_children(client, accession)
                trace = client.trace if explain else None
        finally:
            db.close()
        filtered = _filter_sra_entities(
            runs, strategy=strategy, platform=platform, layout=layout, min_bases=min_bases
        )
        _emit_entities(
            filtered,
            fmt=chosen,
            query={"command": "runs", "accession": accession.strip().upper()},
            fields=_parse_fields(fields),
            max_chars=None,
            include_hints=not no_hints,
            explain=trace,
        )
    except AgentSraError as err:
        _emit_error(err, json_mode=json_mode)


def _filter_sra_entities(
    entities: list[Entity],
    *,
    strategy: str | None = None,
    platform: str | None = None,
    layout: str | None = None,
    min_bases: int | None = None,
) -> list[Entity]:
    out: list[Entity] = []
    for e in entities:
        s = e.structured
        if strategy and str(s.get("strategy") or "").lower() != strategy.strip().lower():
            continue
        if platform and platform.strip().lower() not in str(s.get("platform") or "").lower():
            continue
        if layout and str(s.get("layout") or "").lower() != layout.strip().lower():
            continue
        if min_bases is not None and int(s.get("bases") or 0) < min_bases:
            continue
        out.append(e)
    return out


_SEARCH_TARGETS: frozenset[str] = frozenset({"projects", "samples", "experiments", "runs"})


@app.command("search")
def search_cmd(
    target: Annotated[
        str, typer.Argument(help="Entity level: projects, samples, experiments, or runs.")
    ],
    species: Annotated[
        str | None, typer.Option("--species", help="Organism scientific or common name.")
    ] = None,
    taxid: Annotated[int | None, typer.Option("--taxid", help="NCBI Taxonomy ID.")] = None,
    no_descendants: Annotated[
        bool, typer.Option("--no-descendants", help="Do not include child taxa.")
    ] = False,
    keyword: Annotated[
        list[str] | None, typer.Option("-k", "--keyword", help="Search term (repeatable).")
    ] = None,
    any_keyword: Annotated[
        bool, typer.Option("--any", help="Combine -k keywords with OR instead of AND.")
    ] = False,
    any_term: Annotated[
        list[str] | None,
        typer.Option("--any-term", help="Comma-separated synonyms combined with OR."),
    ] = None,
    exclude: Annotated[
        list[str] | None, typer.Option("--exclude", help="Term to exclude (NOT).")
    ] = None,
    attr: Annotated[
        list[str] | None, typer.Option("--attr", help="BioSample attribute KEY=VALUE (repeatable).")
    ] = None,
    strategy: Annotated[
        str | None, typer.Option("--strategy", help="SRA strategy (e.g. RNA-Seq, WGS, AMPLICON).")
    ] = None,
    library_source: Annotated[
        str | None,
        typer.Option(
            "--library-source", help="SRA library source (e.g. TRANSCRIPTOMIC, METAGENOMIC)."
        ),
    ] = None,
    selection: Annotated[
        str | None,
        typer.Option("--selection", help="SRA library selection (e.g. PolyA, cDNA, RANDOM)."),
    ] = None,
    platform: Annotated[
        str | None,
        typer.Option("--platform", help="Sequencing platform (e.g. ILLUMINA, OXFORD_NANOPORE)."),
    ] = None,
    layout: Annotated[
        str | None, typer.Option("--layout", help="Library layout (PAIRED or SINGLE).")
    ] = None,
    since: Annotated[
        str | None, typer.Option("--since", help="Published on/after YYYY-MM-DD.")
    ] = None,
    until: Annotated[
        str | None, typer.Option("--until", help="Published on/before YYYY-MM-DD.")
    ] = None,
    min_bases: Annotated[
        int | None, typer.Option("--min-bases", help="Minimum total bases.")
    ] = None,
    min_runs: Annotated[
        int | None, typer.Option("--min-runs", help="Minimum SRA runs per project.")
    ] = None,
    require_hint: Annotated[
        str | None,
        typer.Option("--require-hint", help="Filter by hint strength (strong or medium)."),
    ] = None,
    backend: Annotated[
        str, typer.Option("--backend", help="Query backend (ncbi; ena planned for M4).")
    ] = "ncbi",
    raw_query: Annotated[
        str | None, typer.Option("--raw-query", help="Raw Entrez query string.")
    ] = None,
    limit: Annotated[int, typer.Option("--limit", help="Max results returned.")] = 20,
    offset: Annotated[int, typer.Option("--offset", help="Pagination offset.")] = 0,
    fmt: Annotated[str | None, typer.Option("--format", "-f")] = None,
    fields: Annotated[str | None, typer.Option("--fields")] = None,
    max_chars: Annotated[int, typer.Option("--max-chars")] = 6000,
    no_hints: Annotated[bool, typer.Option("--no-hints")] = False,
    explain: Annotated[bool, typer.Option("--explain")] = False,
) -> None:
    """Search NCBI projects, samples, experiments, or runs with domain-agnostic filters."""
    cfg = load_config()
    json_mode = (
        fmt or cfg.default_format or ("table" if sys.stdout.isatty() else "json")
    ) == "json"
    try:
        chosen = _choose_format(fmt, cfg)
        json_mode = chosen == "json"

        tgt = target.strip().lower()
        if tgt not in _SEARCH_TARGETS:
            raise UsageError(
                f"Unknown search target '{target}'.",
                "Use one of: projects, samples, experiments, runs.",
            )
        if backend.strip().lower() != "ncbi":
            raise UsageError(
                f"Backend '{backend}' is not supported yet (ENA planned for M4).",
                "Use --backend ncbi (default).",
            )
        req_hint: HintStrength | None = None
        if require_hint:
            rh = require_hint.strip().lower()
            if rh not in ("strong", "medium"):
                raise UsageError(
                    f"Invalid --require-hint '{require_hint}'.",
                    "Expected 'strong' or 'medium'.",
                )
            req_hint = "strong" if rh == "strong" else "medium"
        if limit < 1 or offset < 0:
            raise UsageError(
                "Invalid pagination: --limit must be >= 1 and --offset must be >= 0.",
                "Example: --limit 20 --offset 0",
            )

        params = SearchParams(
            species=species,
            taxid=taxid,
            no_descendants=no_descendants,
            keywords=tuple(keyword or ()),
            any_keyword=any_keyword,
            any_terms=parse_any_terms(any_term or []),
            excludes=tuple(exclude or ()),
            attrs=parse_attr_filters(attr or []),
            strategy=strategy,
            library_source=library_source,
            selection=selection,
            platform=platform,
            layout=layout,
            since=validate_date(since, "--since"),
            until=validate_date(until, "--until"),
            min_bases=min_bases,
            min_runs=min_runs,
            raw_query=raw_query,
        )

        query_dict: dict[str, Any] = {
            "command": "search",
            "target": tgt,
            "species": species,
            "taxid": taxid,
            "keywords": list(params.keywords),
            "any_terms": [list(g) for g in params.any_terms],
            "attrs": [f"{k}={v}" for k, v in params.attrs],
            "strategy": strategy,
            "library_source": library_source,
            "platform": platform,
            "layout": layout,
            "since": params.since,
            "until": params.until,
            "raw_query": raw_query,
            "limit": limit,
            "offset": offset,
        }

        db = CacheDB(cfg.cache_path)
        try:
            with _client_factory(cfg, db) as client:
                typed_tgt: SearchTarget = tgt  # type: ignore[assignment]
                res = search_entities(
                    client,
                    typed_tgt,
                    params,
                    limit=limit,
                    offset=offset,
                    require_hint=req_hint,
                )
                trace = client.trace if explain else None
            _attach_prior_verdicts(db, res.entities)
        finally:
            db.close()

        if chosen == "json":
            fetched = res.entities[0].provenance.fetched_at if res.entities else _now_iso()
            env = Envelope(
                meta=Meta(
                    query=query_dict,
                    query_id=make_query_id(query_dict),
                    fetched_at=fetched,
                    total=res.total,
                    returned=len(res.entities),
                    offset=offset,
                    recall_caps=res.recall_caps or None,
                    recall_sources=res.recall_sources or None,
                    explain=trace,
                ),
                results=res.entities,
                warnings=res.warnings,
            )
            sys.stdout.write(
                render_json(
                    env,
                    fields=_parse_fields(fields),
                    max_chars=max_chars,
                    include_hints=not no_hints,
                )
            )
        elif chosen == "brief":
            sys.stdout.write(
                render_search_brief(
                    res.entities,
                    target=tgt,
                    total=res.total,
                    offset=offset,
                    max_chars=max_chars,
                    include_hints=not no_hints,
                    warnings=res.warnings,
                )
            )
            if explain and trace:
                sys.stdout.write(
                    "\n## Explain\n```json\n" + json.dumps(trace, indent=2) + "\n```\n"
                )
        elif chosen == "tsv":
            sys.stdout.write(render_tsv(res.entities, fields=_parse_fields(fields)))
        elif chosen == "ids":
            sys.stdout.write(render_ids(res.entities))
        else:
            sys.stdout.write(render_table(res.entities))

        if res.partial:
            raise typer.Exit(code=5)
    except AgentSraError as err:
        _emit_error(err, json_mode=json_mode)


def _attach_prior_verdicts(db: CacheDB, entities: list[Entity]) -> None:
    if not entities:
        return
    verdicts = db.prior_verdicts_for([e.accession for e in entities])
    for ent in entities:
        if ent.accession in verdicts:
            ent.prior_verdicts = verdicts[ent.accession]


_VALID_VERDICTS: frozenset[str] = frozenset({"relevant", "partial", "irrelevant", "unclear"})
_VALID_SCOPES: frozenset[str] = frozenset({"project", "sample", "run"})


@app.command("annotate")
def annotate_cmd(
    accession: Annotated[str, typer.Argument(help="INSDC accession being judged.")],
    verdict: Annotated[str, typer.Option("--verdict", help="relevant|partial|irrelevant|unclear")],
    reason: Annotated[str, typer.Option("--reason", help="Short justification.")],
    quote: Annotated[str, typer.Option("--quote", help="Literal quote from the metadata.")],
    scope: Annotated[str, typer.Option("--scope", help="project|sample|run")] = "project",
    query_id: Annotated[
        str | None, typer.Option("--query-id", help="Optional search query_id.")
    ] = None,
    agent: Annotated[
        str | None, typer.Option("--agent", help="Agent name or model identifier.")
    ] = None,
    fmt: Annotated[str | None, typer.Option("--format", "-f")] = None,
) -> None:
    """Record an agent verdict in SQLite after validating --quote against metadata."""
    cfg = load_config()
    json_mode = (
        fmt or cfg.default_format or ("table" if sys.stdout.isatty() else "json")
    ) == "json"
    try:
        chosen = _choose_format(fmt, cfg, allowed=frozenset({"json", "table"}))
        json_mode = chosen == "json"

        v_norm = verdict.strip().lower()
        if v_norm not in _VALID_VERDICTS:
            raise UsageError(
                f"Invalid --verdict '{verdict}'.",
                "Expected one of: relevant, partial, irrelevant, unclear.",
            )
        s_norm = scope.strip().lower()
        if s_norm not in _VALID_SCOPES:
            raise UsageError(
                f"Invalid --scope '{scope}'.",
                "Expected one of: project, sample, run.",
            )
        if not reason.strip() or not quote.strip():
            raise UsageError(
                "--reason and --quote must be non-empty.",
                "Provide a short reason and a literal substring from the metadata.",
            )

        parsed = parse_accession(accession)
        db = CacheDB(cfg.cache_path)
        try:
            with _client_factory(cfg, db) as client:
                if parsed.entity_type == "bioproject" and s_norm == "project":
                    bundle = fetch_project_bundle(client, parsed.accession)
                    target_entities = [bundle.project, *bundle.studies, *bundle.samples]
                else:
                    target_entities = [fetch_entity(client, parsed.accession)]

            if not verify_quote(quote, target_entities):
                raise UsageError(
                    f"Quote not found in metadata for {parsed.accession}: {quote!r}",
                    f"Copy an exact phrase from `agent-sra brief {parsed.accession}` or `agent-sra get {parsed.accession}`.",
                )

            typed_verdict: Verdict = v_norm  # type: ignore[assignment]
            typed_scope: AnnotationScope = s_norm  # type: ignore[assignment]
            ann = db.add_annotation(
                accession=parsed.accession,
                verdict=typed_verdict,
                scope=typed_scope,
                reason=reason.strip(),
                quote=quote.strip(),
                query_id=query_id.strip() if query_id else None,
                agent=agent.strip() if agent else None,
            )
        finally:
            db.close()

        if chosen == "json":
            sys.stdout.write(
                json.dumps(ann.model_dump(mode="json", exclude_none=True), indent=2) + "\n"
            )
        else:
            sys.stdout.write(
                f"Saved annotation #{ann.id} for {ann.accession} [{ann.verdict}]: {ann.reason}\n"
            )
    except AgentSraError as err:
        _emit_error(err, json_mode=json_mode)


@app.command("annotations")
def annotations_cmd(
    accession: Annotated[
        str | None, typer.Option("--accession", help="Filter by accession.")
    ] = None,
    query_id: Annotated[str | None, typer.Option("--query-id", help="Filter by query_id.")] = None,
    verdict: Annotated[str | None, typer.Option("--verdict", help="Filter by verdict.")] = None,
    fmt: Annotated[str | None, typer.Option("--format", "-f")] = None,
) -> None:
    """List or export saved agent verdicts."""
    cfg = load_config()
    json_mode = (
        fmt or cfg.default_format or ("table" if sys.stdout.isatty() else "json")
    ) == "json"
    try:
        chosen = _choose_format(fmt, cfg, allowed=frozenset({"json", "tsv", "table"}))
        json_mode = chosen == "json"
        db = CacheDB(cfg.cache_path)
        try:
            items = db.list_annotations(accession=accession, query_id=query_id, verdict=verdict)
        finally:
            db.close()

        if chosen == "json":
            payload = {
                "meta": {
                    "tool_version": __version__,
                    "schema_version": SCHEMA_VERSION,
                    "total": len(items),
                },
                "annotations": [a.model_dump(mode="json", exclude_none=True) for a in items],
            }
            sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
        elif chosen == "tsv":
            sys.stdout.write(render_annotations_tsv(items))
        else:
            sys.stdout.write(render_annotations_table(items))
    except AgentSraError as err:
        _emit_error(err, json_mode=json_mode)


@app.command("schema")
def schema_cmd(
    target: Annotated[
        str, typer.Argument(help="Schema target: output, entity, or annotation.")
    ] = "output",
) -> None:
    """Print the JSON Schema for agent-sra outputs."""
    models = {"output": Envelope, "entity": Entity, "annotation": Annotation}
    key = target.strip().lower()
    if key not in models:
        _emit_error(
            UsageError(
                f"Unknown schema target '{target}'.",
                "Use one of: output, entity, annotation.",
            ),
            json_mode=not sys.stdout.isatty(),
        )
    sys.stdout.write(json.dumps(models[key].model_json_schema(), indent=2) + "\n")


@app.command("guide")
def guide_cmd() -> None:
    """Print the short agent usage guide (docs/AGENT_GUIDE.md)."""
    pkg_guide = importlib.resources.files("agent_sra").joinpath("AGENT_GUIDE.md")
    if pkg_guide.is_file():
        sys.stdout.write(pkg_guide.read_text(encoding="utf-8"))
        return
    repo_guide = Path(__file__).resolve().parents[2] / "docs" / "AGENT_GUIDE.md"
    if repo_guide.is_file():
        sys.stdout.write(repo_guide.read_text(encoding="utf-8"))
        return
    _emit_error(
        UsageError(
            "AGENT_GUIDE.md not found in package or repository.",
            "Reinstall agent-sra or check docs/AGENT_GUIDE.md.",
        ),
        json_mode=not sys.stdout.isatty(),
    )


def main() -> None:
    """Console entry point with clean SIGPIPE handling for UNIX pipes (e.g., `| head`)."""
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    app()
