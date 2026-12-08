"""Domain-agnostic BioSample/MIxS attribute normalization, factorization, and structural hints."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict

from agent_sra.core.models import (
    Entity,
    FactorAnalysis,
    FactorRow,
    FactorValue,
    Hint,
    SampleGroup,
    UnusualField,
)

# Universal NCBI BioSample / MIxS attribute key aliases.
ATTRIBUTE_KEY_ALIASES: dict[str, tuple[str, ...]] = {
    "treatment": (
        "treatment",
        "treatments",
        "condition",
        "experimental_condition",
        "intervention",
        "exposure",
        "drug",
        "agent",
        "stress",
        "stimulus",
    ),
    "tissue": (
        "tissue",
        "tissue_type",
        "organism_part",
        "source_name",
        "cell_type",
        "cell_line",
        "anatomical_site",
        "isolation_source",
        "plant_part",
        "body_site",
    ),
    "disease": (
        "disease",
        "disease_state",
        "diagnosis",
        "phenotype",
        "health_state",
        "tumor_type",
        "clinical_status",
    ),
    "time": (
        "time",
        "time_point",
        "timepoint",
        "duration",
        "sampling_time",
        "age",
        "developmental_stage",
        "stage",
    ),
    "genotype": (
        "genotype",
        "strain",
        "cultivar",
        "variety",
        "ecotype",
        "line",
        "breed",
        "genetic_background",
        "mutation",
    ),
    "sex": ("sex", "gender"),
    "host": ("host", "host_organism", "host_disease", "host_tissue_sampled"),
    "environment": ("biome", "habitat"),
    "location": ("geo_loc_name", "geographic_location", "country"),
}

_ALIAS_LOOKUP: dict[str, str] = {
    alias: canonical for canonical, aliases in ATTRIBUTE_KEY_ALIASES.items() for alias in aliases
}
_PRIORITY_ORDER: tuple[str, ...] = tuple(ATTRIBUTE_KEY_ALIASES.keys())

_CONTROL_RE = re.compile(
    r"(?:^|\b)(?:"
    r"control|ctrl|mock|untreated|non-treated|vehicle|saline|healthy|normal|"
    r"wild[- ]?type|wt|baseline|uninfected|placebo|sham|0\s*(?:h|hr|hrs|mM|uM|ug|mg)|"
    r"no\s+\w+|without\s+\w+|non-\w+|prior\s+to\s+\w+"
    r")(?:\b|$)",
    re.IGNORECASE,
)
_ACC_NUM_RE = re.compile(r"^([A-Z]+)(\d+)$")
_MISSING_VALUES = frozenset(
    {"", "na", "n/a", "none", "null", "missing", "not applicable", "not collected"}
)


def normalize_text(raw: str) -> str:
    """Normalize text for grouping/matching without modifying the raw copy."""
    text = unicodedata.normalize("NFKC", raw)
    # Strip diacritics while keeping ASCII letters intact.
    text = "".join(
        ch for ch in unicodedata.normalize("NFD", text) if unicodedata.category(ch) != "Mn"
    )
    text = text.lower().strip()
    return re.sub(r"\s+", " ", text)


def canonicalize_key(raw_key: str) -> str:
    """Map BioSample/MIxS attribute key variants to canonical snake_case keys."""
    norm = normalize_text(raw_key)
    norm = re.sub(r"[^a-z0-9]+", "_", norm).strip("_")
    return _ALIAS_LOOKUP.get(norm, norm or "attribute")


def compress_accessions(accessions: list[str]) -> str:
    """Compress contiguous numeric accessions into ranges (e.g. SAMN001–SAMN006)."""
    if not accessions:
        return ""
    ordered = sorted(set(accessions))
    parsed: list[tuple[str, int, int, str] | tuple[None, None, None, str]] = []
    for acc in ordered:
        m = _ACC_NUM_RE.match(acc)
        if m:
            parsed.append((m.group(1), int(m.group(2)), len(m.group(2)), acc))
        else:
            parsed.append((None, None, None, acc))

    parts: list[str] = []
    i = 0
    while i < len(parsed):
        prefix, num, width, raw = parsed[i]
        if prefix is None or num is None or width is None:
            parts.append(raw)
            i += 1
            continue
        j = i
        while j + 1 < len(parsed):
            n_prefix, n_num, n_width, _ = parsed[j + 1]
            cur_num = parsed[j][1]
            if (
                n_prefix == prefix
                and n_width == width
                and n_num is not None
                and cur_num is not None
                and n_num == cur_num + 1
            ):
                j += 1
            else:
                break
        if j - i >= 2:
            parts.append(f"{parsed[i][3]}–{parsed[j][3]}")
        else:
            for k in range(i, j + 1):
                parts.append(parsed[k][3])
        i = j + 1
    return ", ".join(parts)


def factorize_samples(samples: list[Entity], *, max_factor_values: int = 12) -> FactorAnalysis:
    """Factorize sample attributes into constants, varying experimental factors, and groups."""
    total = len(samples)
    if total == 0:
        return FactorAnalysis(total_samples=0)

    # Track per-key normalized value -> Counter of raw spellings + sample index mapping.
    key_norm_counts: dict[str, Counter[str]] = defaultdict(Counter)
    key_raw_spellings: dict[str, dict[str, Counter[str]]] = defaultdict(
        lambda: defaultdict(Counter)
    )
    sample_values: list[dict[str, str]] = []

    for sample in samples:
        vals: dict[str, str] = {}
        for attr in sample.structured.get("attributes", []):
            key = str(attr.get("key") or "")
            val_norm = str(attr.get("value") or "")
            val_raw = str(attr.get("value_raw") or "")
            if not key or val_norm in _MISSING_VALUES:
                continue
            # Keep first value per canonical key on the same sample to avoid double counting.
            if key not in vals:
                vals[key] = val_norm
                key_norm_counts[key][val_norm] += 1
                key_raw_spellings[key][val_norm][val_raw] += 1
        sample_values.append(vals)

    constants: dict[str, str] = {}
    identifier_keys: list[str] = []
    factor_rows: list[FactorRow] = []

    def _key_sort_key(k: str) -> tuple[int, str]:
        return (_PRIORITY_ORDER.index(k), k) if k in _PRIORITY_ORDER else (len(_PRIORITY_ORDER), k)

    for key in sorted(key_norm_counts.keys(), key=_key_sort_key):
        counts = key_norm_counts[key]
        distinct = len(counts)
        if distinct == 1:
            only_norm = next(iter(counts))
            best_raw = key_raw_spellings[key][only_norm].most_common(1)[0][0]
            constants[key] = best_raw
            continue
        # Unique per sample (e.g., replicate IDs / barcodes) when there are >2 samples.
        is_identifier = (distinct == total and total > 2) or distinct > max_factor_values
        if is_identifier:
            identifier_keys.append(key)
            continue

        values = [
            FactorValue(
                value_raw=key_raw_spellings[key][norm].most_common(1)[0][0],
                value=norm,
                count=cnt,
            )
            for norm, cnt in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]
        factor_rows.append(FactorRow(factor=key, values=values))

    # Build representative display value lookup for grouping.
    display_lookup: dict[tuple[str, str], str] = {
        (row.factor, fv.value): fv.value_raw for row in factor_rows for fv in row.values
    }
    factor_names = [row.factor for row in factor_rows]

    groups: list[SampleGroup] = []
    if factor_names:
        grouped: dict[tuple[tuple[str, str], ...], list[str]] = defaultdict(list)
        for sample, vals in zip(samples, sample_values, strict=True):
            sig = tuple((f, vals.get(f, "")) for f in factor_names)
            grouped[sig].append(sample.accession)

        ordered_groups = sorted(
            grouped.items(),
            key=lambda kv: (-len(kv[1]), kv[0], min(kv[1])),
        )
        for idx, (sig, accs) in enumerate(ordered_groups, start=1):
            factor_dict = {k: display_lookup.get((k, v), v) for k, v in sig if v}
            groups.append(
                SampleGroup(
                    group_id=f"G{idx}",
                    count=len(accs),
                    factors=factor_dict,
                    accessions=sorted(accs),
                    accession_range=compress_accessions(accs),
                )
            )

    # Detect unusual / rare free-text descriptions (appear on <=2 samples and not on everyone).
    desc_counts: Counter[str] = Counter()
    desc_entries: list[tuple[str, str, str]] = []
    for sample in samples:
        desc = str(sample.text.get("description") or "").strip()
        if desc:
            norm_desc = normalize_text(desc)
            desc_counts[norm_desc] += 1
            desc_entries.append((sample.accession, norm_desc, desc))

    unusual: list[UnusualField] = []
    seen_unusual: set[str] = set()
    max_rare = 1 if total <= 3 else max(2, total // 5)
    for acc, norm_desc, raw_desc in desc_entries:
        if desc_counts[norm_desc] <= max_rare and desc_counts[norm_desc] < total:
            if norm_desc not in seen_unusual:
                seen_unusual.add(norm_desc)
                unusual.append(UnusualField(accession=acc, field="description", text=raw_desc))

    # Fallback for projects with no varying BioSample attributes: prefer distinct titles,
    # or fall back to sample_name when titles are identical boilerplate (common in MIMARKS).
    titles_fallback: list[str] = []
    if not factor_rows:
        seen_titles: set[str] = set()
        for sample in samples:
            title = str(sample.text.get("title") or "").strip()
            if title and title not in seen_titles:
                seen_titles.add(title)
                titles_fallback.append(title)
        if len(titles_fallback) <= 1:
            seen_names: set[str] = set()
            sample_names: list[str] = []
            for sample in samples:
                sname = str(sample.structured.get("sample_name") or "").strip()
                if sname and sname not in seen_names:
                    seen_names.add(sname)
                    sample_names.append(sname)
            if len(sample_names) > len(titles_fallback):
                titles_fallback = sample_names

    return FactorAnalysis(
        total_samples=total,
        factors=factor_rows,
        constants=constants,
        identifier_keys=identifier_keys,
        groups=groups,
        unusual_fields=unusual,
        sample_titles_fallback=titles_fallback,
    )


def detect_project_hints(
    project: Entity,
    experiments: list[Entity],
    runs: list[Entity],
    analysis: FactorAnalysis,
) -> list[Hint]:
    """Generate domain-agnostic structural cautions and control/contrast role hints."""
    hints: list[Hint] = list(project.hints)

    if not runs:
        hints.append(
            Hint(
                kind="caution",
                label="no_sra_runs",
                field="links.runs",
                span=None,
                method="structure",
                strength="strong",
            )
        )

    strategies = sorted(
        {str(e.structured.get("strategy")) for e in experiments if e.structured.get("strategy")}
    )
    if len(strategies) > 1:
        hints.append(
            Hint(
                kind="caution",
                label=f"mixed_strategies ({', '.join(strategies)})",
                field="structured.strategy",
                span=None,
                method="structure",
                strength="medium",
            )
        )

    layouts = sorted(
        {str(e.structured.get("layout")) for e in experiments if e.structured.get("layout")}
    )
    if len(layouts) > 1:
        hints.append(
            Hint(
                kind="caution",
                label=f"mixed_layouts ({', '.join(layouts)})",
                field="structured.layout",
                span=None,
                method="structure",
                strength="medium",
            )
        )

    platforms = sorted(
        {str(e.structured.get("platform")) for e in experiments if e.structured.get("platform")}
    )
    if len(platforms) > 1:
        hints.append(
            Hint(
                kind="caution",
                label=f"mixed_platforms ({', '.join(platforms)})",
                field="structured.platform",
                span=None,
                method="structure",
                strength="medium",
            )
        )

    # Control / contrast detection across varying factors.
    for row in analysis.factors:
        control_vals = [fv for fv in row.values if _CONTROL_RE.search(fv.value_raw)]
        non_control_vals = [fv for fv in row.values if not _CONTROL_RE.search(fv.value_raw)]
        if control_vals:
            for cv in control_vals:
                matching_groups = [
                    g.group_id for g in analysis.groups if g.factors.get(row.factor) == cv.value_raw
                ]
                group_note = f" ({', '.join(matching_groups[:6])})" if matching_groups else ""
                hints.append(
                    Hint(
                        kind="role",
                        label=f"control{group_note}",
                        field=f"attributes.{row.factor}",
                        span=cv.value_raw,
                        method="exact_key",
                        strength="strong",
                    )
                )
            if non_control_vals:
                hints.append(
                    Hint(
                        kind="role",
                        label=f"contrast_groups ({len(non_control_vals)} non-control values)",
                        field=f"attributes.{row.factor}",
                        span=non_control_vals[0].value_raw,
                        method="contrast",
                        strength="medium",
                    )
                )

    return hints
