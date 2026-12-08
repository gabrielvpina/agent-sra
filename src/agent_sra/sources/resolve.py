"""High-level NCBI resolution for accessions, hierarchy traversal, and project bundles."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from agent_sra.accessions import ParsedAccession, entrez_term, parse_accession
from agent_sra.core.factors import detect_project_hints, factorize_samples
from agent_sra.core.hints import filter_by_hint_strength, match_query_hints, rank_entities
from agent_sra.core.models import Entity, FactorAnalysis, Hint, HintStrength, Provenance
from agent_sra.core.query import SearchParams, build_entrez_query
from agent_sra.sources.entrez import ApiError, EntrezClient, NotFoundError, RateLimitError
from agent_sra.sources.parsers import (
    parse_bioproject_xml,
    parse_biosample_xml,
    parse_sra_esummary,
    parse_sra_xml,
)


def _now_iso() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class ProjectBundle:
    project: Entity
    studies: list[Entity] = field(default_factory=list)
    samples: list[Entity] = field(default_factory=list)
    experiments: list[Entity] = field(default_factory=list)
    runs: list[Entity] = field(default_factory=list)
    total_samples_found: int = 0
    total_experiments_found: int = 0
    analysis: FactorAnalysis = field(default_factory=lambda: FactorAnalysis(total_samples=0))
    hints: list[Hint] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    partial: bool = False


def _search_uids(client: EntrezClient, parsed: ParsedAccession, *, retmax: int = 500) -> list[str]:
    uids, _count, _res = client.esearch(parsed.entrez_db, entrez_term(parsed), retmax=retmax)
    if not uids:
        raise NotFoundError(
            f"Accession {parsed.accession} was not found in NCBI {parsed.entrez_db}.",
            "Verify the accession spelling or check if it is still private/embargoed.",
        )
    return uids


def fetch_entity(client: EntrezClient, raw_accession: str) -> Entity:
    """Fetch a single entity of any supported INSDC accession type."""
    parsed = parse_accession(raw_accession)
    uids = _search_uids(client, parsed, retmax=50)

    if parsed.entity_type == "bioproject":
        batches = client.efetch_batches("bioproject", uids[:1])
        prov = Provenance(fetched_at=batches[0].fetched_at, cache=batches[0].from_cache)
        entities = parse_bioproject_xml(batches[0].body, prov)
        for ent in entities:
            if ent.accession == parsed.accession:
                return ent
        if entities:
            return entities[0]
        raise NotFoundError(
            f"BioProject XML for {parsed.accession} returned no records.",
            "Retry later or inspect raw NCBI output with --explain.",
        )

    if parsed.entity_type == "biosample":
        batches = client.efetch_batches("biosample", uids[:1])
        prov = Provenance(fetched_at=batches[0].fetched_at, cache=batches[0].from_cache)
        entities = parse_biosample_xml(batches[0].body, prov)
        for ent in entities:
            if ent.accession == parsed.accession:
                return ent
        if entities:
            return entities[0]
        raise NotFoundError(
            f"BioSample XML for {parsed.accession} returned no records.",
            "Retry later or inspect with --explain.",
        )

    # SRA entities (study, experiment, sra_sample, run): fetch full EXPERIMENT_PACKAGE_SET.
    fetch_uids = uids[:1] if parsed.entity_type == "study" else uids[:20]
    batches = client.efetch_batches("sra", fetch_uids)
    prov = Provenance(fetched_at=batches[0].fetched_at, cache=batches[0].from_cache)
    parsed_sra = parse_sra_xml(batches[0].body, prov)
    bucket_map = {
        "study": "studies",
        "experiment": "experiments",
        "sra_sample": "sra_samples",
        "run": "runs",
    }
    bucket = parsed_sra[bucket_map[parsed.entity_type]]
    for ent in bucket:
        if ent.accession == parsed.accession:
            return ent
    if bucket:
        return bucket[0]
    raise NotFoundError(
        f"SRA record {parsed.accession} not found in fetched package.",
        "Verify the accession or inspect with --explain.",
    )


def fetch_samples(
    client: EntrezClient, raw_accession: str, *, max_samples: int | None = None
) -> tuple[list[Entity], int]:
    """Fetch BioSamples linked to a BioProject, BioSample, Study, Experiment, or Run."""
    parsed = parse_accession(raw_accession)
    uids = _search_uids(client, parsed, retmax=500)

    if parsed.entity_type == "biosample":
        bs_uids = uids
    elif parsed.entity_type == "bioproject":
        bs_uids = client.elink("bioproject", "biosample", uids[:1])
    else:
        bs_uids = client.elink("sra", "biosample", uids)

    total_found = len(bs_uids)
    if max_samples is not None and total_found > max_samples:
        bs_uids = bs_uids[:max_samples]

    if not bs_uids:
        return [], 0

    samples: list[Entity] = []
    seen: set[str] = set()
    for batch in client.efetch_batches("biosample", bs_uids):
        prov = Provenance(fetched_at=batch.fetched_at, cache=batch.from_cache)
        for sample in parse_biosample_xml(batch.body, prov):
            if sample.accession not in seen:
                seen.add(sample.accession)
                samples.append(sample)
    samples.sort(key=lambda e: e.accession)
    return samples, total_found


def fetch_sra_children(
    client: EntrezClient, raw_accession: str, *, max_experiments: int | None = None
) -> tuple[list[Entity], list[Entity], list[str], int]:
    """Fetch SRA Experiments and Runs under any BioProject, BioSample, Study, Experiment, or Run."""
    parsed = parse_accession(raw_accession)
    uids = _search_uids(client, parsed, retmax=500)

    if parsed.entrez_db == "sra":
        sra_uids = uids
    else:
        sra_uids = client.elink(
            parsed.entrez_db, "sra", uids[:1] if parsed.entity_type == "bioproject" else uids
        )

    total_found = len(sra_uids)
    if max_experiments is not None and total_found > max_experiments:
        sra_uids = sra_uids[:max_experiments]

    if not sra_uids:
        return [], [], [], 0

    summaries, res = client.esummary("sra", sra_uids)
    prov = Provenance(
        fetched_at=res.fetched_at if res else _now_iso(),
        cache=res.from_cache if res else False,
    )
    experiments, runs = parse_sra_esummary(summaries, prov)
    return experiments, runs, sra_uids, total_found


def fetch_project_bundle(
    client: EntrezClient, raw_accession: str, *, max_samples: int = 500
) -> ProjectBundle:
    """Fetch BioProject + BioSamples + SRA summary + factor analysis, tolerating partial failure."""
    parsed = parse_accession(raw_accession)
    if parsed.entity_type != "bioproject":
        raise NotFoundError(
            f"{parsed.accession} is a {parsed.entity_type}, not a BioProject.",
            "Pass a PRJNA/PRJEB/PRJDB accession for project brief/factors.",
        )

    project = fetch_entity(client, parsed.accession)
    bundle = ProjectBundle(project=project)

    try:
        samples, total_found = fetch_samples(client, parsed.accession, max_samples=max_samples)
        bundle.samples = samples
        bundle.total_samples_found = total_found
    except (ApiError, RateLimitError) as exc:
        bundle.partial = True
        bundle.warnings.append(f"Failed to load BioSamples: {exc.message}")

    sra_uids: list[str] = []
    try:
        experiments, runs, sra_uids, total_sra = fetch_sra_children(
            client, parsed.accession, max_experiments=max_samples
        )
        bundle.experiments = experiments
        bundle.runs = runs
        bundle.total_experiments_found = total_sra
    except (ApiError, RateLimitError) as exc:
        bundle.partial = True
        bundle.warnings.append(f"Failed to load SRA experiments/runs: {exc.message}")

    # Fallback for ENA/DDBJ projects where NCBI lacks bioproject->biosample elinks:
    # resolve BioSample accessions directly from SRA esummary links (capped by max_samples).
    if not bundle.samples and bundle.experiments:
        bs_accs = sorted({a for e in bundle.experiments for a in e.links.get("biosample", []) if a})
        if bs_accs:
            bundle.total_samples_found = len(bs_accs)
            capped_accs = bs_accs[:max_samples]
            try:
                bs_uids_from_sra: list[str] = []
                for idx in range(0, len(capped_accs), 50):
                    chunk = capped_accs[idx : idx + 50]
                    q = " OR ".join(f"{a}[Accession]" for a in chunk)
                    found_uids, _, _ = client.esearch("biosample", q, retmax=len(chunk) + 10)
                    bs_uids_from_sra.extend(found_uids)
                seen_bs: set[str] = set()
                for batch in client.efetch_batches("biosample", bs_uids_from_sra):
                    prov = Provenance(fetched_at=batch.fetched_at, cache=batch.from_cache)
                    for sample in parse_biosample_xml(batch.body, prov):
                        if sample.accession not in seen_bs:
                            seen_bs.add(sample.accession)
                            bundle.samples.append(sample)
                bundle.samples.sort(key=lambda e: e.accession)
            except (ApiError, RateLimitError) as exc:
                bundle.partial = True
                bundle.warnings.append(f"Failed to load ENA-linked BioSamples: {exc.message}")

    # shortcut: fetch 1 SRA experiment XML to extract study abstract and PMIDs without downloading huge XML sets; upgrade if multi-study BioProjects need all study abstracts.
    if sra_uids:
        try:
            first_batch = client.efetch_batches("sra", sra_uids[:1])
            if first_batch:
                prov = Provenance(
                    fetched_at=first_batch[0].fetched_at,
                    cache=first_batch[0].from_cache,
                )
                sra_xml = parse_sra_xml(first_batch[0].body, prov)
                bundle.studies = sra_xml["studies"]
                if not bundle.samples and sra_xml["sra_samples"]:
                    bundle.samples = sra_xml["sra_samples"]
                    bundle.total_samples_found = len(bundle.samples)
        except (ApiError, RateLimitError) as exc:
            bundle.partial = True
            bundle.warnings.append(f"Failed to load SRA study abstract: {exc.message}")

    bundle.analysis = factorize_samples(bundle.samples)
    bundle.hints = detect_project_hints(
        bundle.project, bundle.experiments, bundle.runs, bundle.analysis
    )
    return bundle


SearchTarget = Literal["projects", "samples", "experiments", "runs"]


@dataclass
class SearchResult:
    entities: list[Entity] = field(default_factory=list)
    total: int = 0
    warnings: list[str] = field(default_factory=list)
    recall_caps: dict[str, int] = field(default_factory=dict)
    recall_sources: dict[str, list[str]] = field(default_factory=dict)
    partial: bool = False


def resolve_taxid(client: EntrezClient, species: str) -> int | None:
    """Resolve an organism name to NCBI TaxID (cached 30 days in SQLite)."""
    clean = species.strip()
    if not clean:
        return None
    uids, _count, _res = client.esearch("taxonomy", f'"{clean}"[Scientific Name]', retmax=5)
    if not uids:
        uids, _count, _res = client.esearch("taxonomy", f'"{clean}"[All Names]', retmax=5)
    if uids and uids[0].isdigit():
        return int(uids[0])
    return None


def _empty_search_warning(target: SearchTarget, params: SearchParams) -> str:
    hints: list[str] = []
    if params.strategy:
        hints.append("retry without --strategy")
    if params.keywords or params.any_terms:
        hints.append("broaden terms with --any-term")
    if params.species:
        hints.append("verify --species spelling or pass --taxid")
    advice = "; ".join(hints) if hints else "broaden filters or inspect query with --explain"
    return f"No {target} matched the query; {advice}."


def _fetch_bioprojects_by_uids(client: EntrezClient, uids: list[str]) -> list[Entity]:
    if not uids:
        return []
    out: list[Entity] = []
    seen: set[str] = set()
    for batch in client.efetch_batches("bioproject", uids):
        prov = Provenance(fetched_at=batch.fetched_at, cache=batch.from_cache)
        for ent in parse_bioproject_xml(batch.body, prov):
            if ent.accession not in seen:
                seen.add(ent.accession)
                out.append(ent)
    return out


def search_entities(
    client: EntrezClient,
    target: SearchTarget,
    params: SearchParams,
    *,
    limit: int = 20,
    offset: int = 0,
    require_hint: HintStrength | None = None,
    retmax: int = 500,
) -> SearchResult:
    """Search NCBI projects, samples, experiments, or runs with safe recall caps."""
    taxid = params.taxid
    warnings: list[str] = []
    if taxid is None and params.species and not params.raw_query:
        taxid = resolve_taxid(client, params.species)
        if taxid is None:
            warnings.append(
                f"Could not resolve TaxID for '{params.species}'; falling back to organism text filter."
            )

    if target == "projects":
        return _search_projects(
            client,
            params,
            taxid=taxid,
            limit=limit,
            offset=offset,
            require_hint=require_hint,
            retmax=retmax,
            initial_warnings=warnings,
        )

    if target == "samples":
        term = build_entrez_query(params, db="biosample", resolved_taxid=taxid)
        uids, total, _res = client.esearch("biosample", term, retmax=retmax)
        if not uids:
            warnings.append(_empty_search_warning(target, params))
            return SearchResult(total=0, warnings=warnings, recall_caps={"biosample": retmax})
        # shortcut: fetch a bounded window (offset + max(limit*3, 60)) before local ranking; raise if deep pagination is needed.
        window = uids[: min(len(uids), offset + max(limit * 3, 60))]
        samples: list[Entity] = []
        seen: set[str] = set()
        for batch in client.efetch_batches("biosample", window):
            prov = Provenance(fetched_at=batch.fetched_at, cache=batch.from_cache)
            for s in parse_biosample_xml(batch.body, prov):
                if s.accession not in seen:
                    seen.add(s.accession)
                    s.hints.extend(
                        match_query_hints(
                            s, terms=params.all_search_terms, attr_filters=list(params.attrs)
                        )
                    )
                    samples.append(s)
        filtered = filter_by_hint_strength(rank_entities(samples), require_hint)
        page = filtered[offset : offset + limit]
        if not page:
            warnings.append(_empty_search_warning(target, params))
        return SearchResult(
            entities=page,
            total=min(total, len(filtered)) if require_hint else total,
            warnings=warnings,
            recall_caps={"biosample": retmax},
        )

    # experiments or runs -> search SRA and parse lightweight esummary JSON.
    term = build_entrez_query(params, db="sra", resolved_taxid=taxid)
    uids, total, _res = client.esearch("sra", term, retmax=retmax)
    if not uids:
        warnings.append(_empty_search_warning(target, params))
        return SearchResult(total=0, warnings=warnings, recall_caps={"sra": retmax})

    window = uids[: min(len(uids), offset + max(limit * 3, 60))]
    summaries, res = client.esummary("sra", window)
    prov = Provenance(
        fetched_at=res.fetched_at if res else _now_iso(),
        cache=res.from_cache if res else False,
    )
    experiments, runs = parse_sra_esummary(summaries, prov)
    items = experiments if target == "experiments" else runs
    if target == "runs" and params.min_bases is not None:
        items = [r for r in items if int(r.structured.get("bases") or 0) >= params.min_bases]
    for item in items:
        item.hints.extend(
            match_query_hints(item, terms=params.all_search_terms, attr_filters=list(params.attrs))
        )
    filtered = filter_by_hint_strength(rank_entities(items), require_hint)
    page = filtered[offset : offset + limit]
    if not page:
        warnings.append(_empty_search_warning(target, params))
    return SearchResult(
        entities=page,
        total=len(filtered) if (params.min_bases or require_hint) else total,
        warnings=warnings,
        recall_caps={"sra": retmax},
    )


def _search_projects(
    client: EntrezClient,
    params: SearchParams,
    *,
    taxid: int | None,
    limit: int,
    offset: int,
    require_hint: HintStrength | None,
    retmax: int,
    initial_warnings: list[str],
) -> SearchResult:
    warnings = list(initial_warnings)
    recall_caps: dict[str, int] = {}
    partial = False

    # Case 1: --raw-query targets bioproject directly.
    if params.raw_query:
        bp_uids, total, _ = client.esearch("bioproject", params.raw_query.strip(), retmax=retmax)
        recall_caps["bioproject"] = retmax
        if not bp_uids:
            warnings.append(_empty_search_warning("projects", params))
            return SearchResult(total=0, warnings=warnings, recall_caps=recall_caps)
        window = bp_uids[: min(len(bp_uids), offset + max(limit * 3, 60))]
        projects = _fetch_bioprojects_by_uids(client, window)
        for p in projects:
            p.structured["recall_sources"] = ["bioproject"]
        ranked = rank_entities(projects)
        return SearchResult(
            entities=ranked[offset : offset + limit],
            total=total,
            warnings=warnings,
            recall_caps=recall_caps,
            recall_sources={p.accession: ["bioproject"] for p in ranked[offset : offset + limit]},
        )

    # Case 2: SRA-exclusive filters present -> anchor on SRA first so we never pull incompatible BioProjects (§6.2).
    if params.has_sra_filters:
        sra_term = build_entrez_query(params, db="sra", resolved_taxid=taxid)
        sra_uids, sra_total, _ = client.esearch("sra", sra_term, retmax=retmax)
        recall_caps["sra"] = retmax
        if not sra_uids:
            warnings.append(_empty_search_warning("projects", params))
            return SearchResult(total=0, warnings=warnings, recall_caps=recall_caps)

        # Group SRA stats by BioProject accession directly from esummary.
        # shortcut: scan up to 3 pages (1500 SRA experiments) if one huge project eats the first 500 slots.
        bp_stats: dict[str, dict[str, object]] = {}
        run_counts: dict[str, int] = defaultdict(int)
        base_totals: dict[str, int] = defaultdict(int)
        strats: dict[str, set[str]] = defaultdict(set)
        plats: dict[str, set[str]] = defaultdict(set)
        layouts: dict[str, set[str]] = defaultdict(set)
        orgs: dict[str, dict[str, object]] = {}

        def _ingest_sra_uids(batch_uids: list[str]) -> None:
            summaries, res = client.esummary("sra", batch_uids)
            prov = Provenance(
                fetched_at=res.fetched_at if res else _now_iso(),
                cache=res.from_cache if res else False,
            )
            experiments, runs = parse_sra_esummary(summaries, prov)
            for r in runs:
                for bp_acc in r.links.get("bioproject", []):
                    run_counts[bp_acc] += 1
                    base_totals[bp_acc] += int(r.structured.get("bases") or 0)
            for e in experiments:
                for bp_acc in e.links.get("bioproject", []):
                    if e.structured.get("strategy"):
                        strats[bp_acc].add(str(e.structured["strategy"]))
                    if e.structured.get("platform"):
                        plats[bp_acc].add(str(e.structured["platform"]))
                    if e.structured.get("layout"):
                        layouts[bp_acc].add(str(e.structured["layout"]))
                    if bp_acc not in orgs and isinstance(e.structured.get("organism"), dict):
                        orgs[bp_acc] = e.structured["organism"]
                    bp_stats.setdefault(bp_acc, {})

        _ingest_sra_uids(sra_uids)
        scanned = len(sra_uids)
        target_pool = max(limit * 2, 15)
        for page_idx in (1, 2):
            distinct_now = set(bp_stats.keys()) | set(run_counts.keys())
            if len(distinct_now) >= target_pool or scanned >= sra_total:
                break
            more_uids, _, _ = client.esearch(
                "sra", sra_term, retmax=retmax, retstart=page_idx * retmax
            )
            if not more_uids:
                break
            _ingest_sra_uids(more_uids)
            scanned += len(more_uids)
            recall_caps["sra"] = scanned

        candidate_accs = sorted(set(bp_stats.keys()) | set(run_counts.keys()))
        if params.min_runs is not None:
            candidate_accs = [a for a in candidate_accs if run_counts[a] >= params.min_runs]
        if params.min_bases is not None:
            candidate_accs = [a for a in candidate_accs if base_totals[a] >= params.min_bases]

        if not candidate_accs:
            warnings.append(_empty_search_warning("projects", params))
            return SearchResult(total=0, warnings=warnings, recall_caps=recall_caps)

        # Fetch BioProject XML for a bounded candidate window.
        fetch_accs = candidate_accs[: min(len(candidate_accs), offset + max(limit * 3, 60))]
        acc_query = " OR ".join(f"{a}[PRJA]" for a in fetch_accs)
        bp_uids, _, _ = client.esearch("bioproject", acc_query, retmax=len(fetch_accs) + 10)
        projects = _fetch_bioprojects_by_uids(client, bp_uids)
        by_acc = {p.accession: p for p in projects}

        enriched: list[Entity] = []
        for acc in fetch_accs:
            ent = by_acc.get(acc)
            if ent is None:
                continue
            if not ent.structured.get("organism") and acc in orgs:
                ent.structured["organism"] = orgs[acc]
            ent.structured["run_count"] = run_counts[acc]
            ent.structured["bases"] = base_totals[acc]
            if strats[acc]:
                ent.structured["strategy"] = ", ".join(sorted(strats[acc]))
            if plats[acc]:
                ent.structured["platform"] = ", ".join(sorted(plats[acc]))
            if layouts[acc]:
                ent.structured["layout"] = ", ".join(sorted(layouts[acc]))
            ent.structured["recall_sources"] = ["sra"]
            ent.hints.extend(
                match_query_hints(
                    ent, terms=params.all_search_terms, attr_filters=list(params.attrs)
                )
            )
            enriched.append(ent)

        filtered = filter_by_hint_strength(rank_entities(enriched), require_hint)
        page = filtered[offset : offset + limit]
        if not page:
            warnings.append(_empty_search_warning("projects", params))
        total_out = (
            len(filtered)
            if (require_hint or len(fetch_accs) == len(candidate_accs))
            else len(candidate_accs)
        )
        return SearchResult(
            entities=page,
            total=total_out,
            warnings=warnings,
            recall_caps=recall_caps,
            recall_sources={p.accession: ["sra"] for p in page},
        )

    # Case 3: No SRA-exclusive filters -> multi-DB union across bioproject + biosample + sra (§6.2).
    bp_uid_sources: dict[str, list[str]] = defaultdict(list)

    def _record_sources(uids: list[str], source: str) -> None:
        for u in uids:
            if source not in bp_uid_sources[u]:
                bp_uid_sources[u].append(source)

    for db_name in ("bioproject", "biosample", "sra"):
        recall_caps[db_name] = retmax
        try:
            term = build_entrez_query(params, db=db_name, resolved_taxid=taxid)
            uids, _, _ = client.esearch(db_name, term, retmax=retmax)
            if not uids:
                continue
            if db_name == "bioproject":
                _record_sources(uids, "bioproject")
            else:
                linked_bp = client.elink(db_name, "bioproject", uids)
                _record_sources(linked_bp, db_name)
        except (ApiError, RateLimitError) as exc:
            partial = True
            warnings.append(f"Search on {db_name} failed ({exc.message}); returning partial union.")

    if not bp_uid_sources:
        warnings.append(_empty_search_warning("projects", params))
        return SearchResult(total=0, warnings=warnings, recall_caps=recall_caps, partial=partial)

    # Prefer BioProjects found in multiple databases first, then deterministic UID order.
    ordered_uids = sorted(
        bp_uid_sources.keys(),
        key=lambda u: (-len(bp_uid_sources[u]), int(u) if u.isdigit() else 0, u),
    )
    window_uids = ordered_uids[: min(len(ordered_uids), offset + max(limit * 3, 60))]
    projects = _fetch_bioprojects_by_uids(client, window_uids)

    # Map per-UID recall sources back onto fetched projects.
    uid_by_acc_sources: dict[str, list[str]] = {}
    fallback_sources = sorted({s for srcs in bp_uid_sources.values() for s in srcs})
    for p in projects:
        p.hints.extend(
            match_query_hints(p, terms=params.all_search_terms, attr_filters=list(params.attrs))
        )
        p_uid = str(p.structured.get("uid") or "")
        src_list = sorted(bp_uid_sources.get(p_uid, fallback_sources))
        p.structured["recall_sources"] = src_list
        uid_by_acc_sources[p.accession] = src_list

    filtered = filter_by_hint_strength(rank_entities(projects), require_hint)
    page = filtered[offset : offset + limit]
    if not page:
        warnings.append(_empty_search_warning("projects", params))
    return SearchResult(
        entities=page,
        total=len(filtered) if require_hint else len(ordered_uids),
        warnings=warnings,
        recall_caps=recall_caps,
        recall_sources={p.accession: uid_by_acc_sources.get(p.accession, []) for p in page},
        partial=partial,
    )
