"""Compact Markdown brief renderer for agents with explicit character budget."""

from __future__ import annotations

import re
from collections import Counter

from agent_sra.core.factors import normalize_text
from agent_sra.core.models import Entity, FactorAnalysis, Hint

_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _same_prose(a: str, b: str) -> bool:
    return _ALNUM_RE.sub("", normalize_text(a)) == _ALNUM_RE.sub("", normalize_text(b))


def _format_bases(total_bases: int) -> str:
    if total_bases >= 10**12:
        return f"{total_bases / 10**12:.2f} Tb"
    if total_bases >= 10**9:
        return f"{total_bases / 10**9:.1f} Gb"
    if total_bases >= 10**6:
        return f"{total_bases / 10**6:.1f} Mb"
    if total_bases > 0:
        return f"{total_bases / 10**3:.1f} Kb"
    return "0"


def _top_values(items: list[str | None], limit: int = 3) -> str:
    counts = Counter(x for x in items if x)
    if not counts:
        return "unknown"
    parts = [v if len(counts) == 1 else f"{v} ({c})" for v, c in counts.most_common(limit)]
    if len(counts) > limit:
        parts.append(f"+{len(counts) - limit} more")
    return ", ".join(parts)


def _format_platform(platform: object, instrument: object) -> str | None:
    p = str(platform or "").strip()
    i = str(instrument or "").strip()
    if p and i:
        return i if i.lower().startswith(p.lower()) else f"{p} {i}"
    return i or p or None


def render_project_brief(
    project: Entity,
    *,
    studies: list[Entity],
    samples: list[Entity],
    experiments: list[Entity],
    runs: list[Entity],
    analysis: FactorAnalysis,
    hints: list[Hint],
    total_samples_found: int | None = None,
    total_experiments_found: int | None = None,
    max_chars: int = 6000,
    include_hints: bool = True,
) -> str:
    """Render a deterministic, budget-bounded Markdown dossier for an agent."""
    acc = project.accession
    title = str(project.text.get("title") or project.text.get("name") or "(no title)").strip()

    org = project.structured.get("organism") or {}
    if not org and samples:
        org = samples[0].structured.get("organism") or {}
    org_name = org.get("name") or "unknown"
    org_taxid = org.get("taxid")
    org_str = f"{org_name} (taxid {org_taxid})" if org_taxid else org_name

    sample_count = total_samples_found if total_samples_found is not None else len(samples)
    exp_count = total_experiments_found if total_experiments_found is not None else len(experiments)
    total_bases = sum(int(r.structured.get("bases") or 0) for r in runs)
    strategies = _top_values([e.structured.get("strategy") for e in experiments])
    platforms = _top_values(
        [
            _format_platform(e.structured.get("platform"), e.structured.get("instrument"))
            for e in experiments
        ]
    )
    layouts = _top_values([e.structured.get("layout") for e in experiments])
    released = (
        project.structured.get("released")
        or next((r.structured.get("released") for r in runs if r.structured.get("released")), None)
        or "unknown"
    )

    link_bits: list[str] = []
    study_accs = sorted(
        {s.accession for s in studies} | {a for e in experiments for a in e.links.get("study", [])}
    )
    if study_accs:
        link_bits.append(", ".join(study_accs[:4]))
    pmids = sorted(
        set(project.links.get("pmid", [])) | {p for s in studies for p in s.links.get("pmid", [])}
    )
    if pmids:
        link_bits.append("PMID " + ", ".join(pmids[:4]))
    subprojects = project.links.get("subprojects", [])
    if subprojects:
        link_bits.append(f"subprojects: {len(subprojects)} ({', '.join(subprojects[:4])})")

    header_lines = [
        f"# {acc} — {title}",
        f"organism: {org_str} · samples: {sample_count} · experiments: {exp_count} · runs: {len(runs)}",
        f"strategy: {strategies} · platform: {platforms} · layout: {layouts} · bases: {_format_bases(total_bases)} · released: {released}",
    ]
    if link_bits:
        header_lines.append("links: " + " · ".join(link_bits))
    header = "\n".join(header_lines)

    # Experimental factors section (never truncated).
    factors_lines: list[str] = []
    if analysis.factors:
        factors_lines.append("## Experimental factors (from sample attributes)")
        factors_lines.append("| factor | values (n) |")
        factors_lines.append("|---|---|")
        for row in analysis.factors:
            vals_str = " · ".join(f"{fv.value_raw} ({fv.count})" for fv in row.values)
            factors_lines.append(f"| {row.factor} | {vals_str} |")
        if analysis.constants:
            const_str = ", ".join(f"{k}={v}" for k, v in sorted(analysis.constants.items()))
            factors_lines.append(f"constant: {const_str}")
    elif analysis.sample_titles_fallback:
        factors_lines.append("## Sample titles / names (no varying attributes)")
        for t in analysis.sample_titles_fallback[:12]:
            factors_lines.append(f"- {t}")
        if len(analysis.sample_titles_fallback) > 12:
            factors_lines.append(
                f"- ... (+{len(analysis.sample_titles_fallback) - 12} more; use: agent-sra samples {acc} --format tsv)"
            )
        if analysis.constants:
            const_str = ", ".join(f"{k}={v}" for k, v in sorted(analysis.constants.items()))
            factors_lines.append(f"constant: {const_str}")
    elif analysis.constants:
        factors_lines.append("## Constant sample attributes")
        factors_lines.append(", ".join(f"{k}={v}" for k, v in sorted(analysis.constants.items())))
    factors_section = "\n".join(factors_lines)

    # Description & study abstract (only include abstract if materially different).
    proj_desc = str(project.text.get("description") or "").strip()
    study_abstracts = [
        str(s.text.get("abstract") or "").strip()
        for s in studies
        if str(s.text.get("abstract") or "").strip()
    ]
    diff_abstract = ""
    if study_abstracts and not _same_prose(study_abstracts[0], proj_desc):
        diff_abstract = study_abstracts[0]

    # Sample groups.
    group_lines: list[str] = []
    for g in analysis.groups:
        f_desc = " · ".join(f"{k}={v}" for k, v in g.factors.items())
        group_lines.append(f"- {g.group_id} ({g.count}): {f_desc} → {g.accession_range}")

    # Hints section.
    hint_lines: list[str] = []
    if include_hints and hints:
        for h in hints:
            span_bit = f' "{h.span}"' if h.span else ""
            hint_lines.append(f"- {h.kind}: {h.label} — {h.field}{span_bit}")

    # Prior agent verdicts recorded via `agent-sra annotate`.
    prior_lines = [
        f"- {v.verdict} ({v.created_at[:10]}"
        + (f", {v.agent}" if v.agent else "")
        + f'): {v.reason} — "{v.quote}"'
        for v in project.prior_verdicts[:5]
    ]

    # Unusual free-text fields.
    unusual_lines = [f'- {u.accession} {u.field}: "{u.text}"' for u in analysis.unusual_fields]

    truncated_notes: list[str] = []
    if total_samples_found is not None and total_samples_found > len(samples):
        truncated_notes.append(
            f"Sampled {len(samples)} of {total_samples_found} BioSamples. "
            f"Use: agent-sra samples {acc} --format tsv"
        )
    if total_experiments_found is not None and total_experiments_found > len(experiments):
        truncated_notes.append(
            f"Sampled {len(experiments)} of {total_experiments_found} SRA experiments (run/base totals reflect sampled subset). "
            f"Use: agent-sra runs {acc} --format tsv"
        )

    next_commands = "\n".join(
        [
            "## Next commands",
            f"- agent-sra samples {acc} --format json",
            f"- agent-sra runs {acc} --format tsv",
            f"- agent-sra factors {acc}",
        ]
    )

    def _assemble(
        desc_text: str,
        abs_text: str,
        g_lines: list[str],
        h_lines: list[str],
        u_lines: list[str],
        t_notes: list[str],
    ) -> str:
        sections: list[str] = [header]
        if desc_text:
            sections.append(f"## Project description (BioProject)\n{desc_text}")
        if abs_text:
            sections.append(
                f"## Study abstract (SRA) — differs from project description\n{abs_text}"
            )
        if factors_section:
            sections.append(factors_section)
        if g_lines:
            sections.append("## Sample groups\n" + "\n".join(g_lines))
        if h_lines:
            sections.append("## Tool hints (heuristic, check against text)\n" + "\n".join(h_lines))
        if prior_lines:
            sections.append("## Prior verdicts\n" + "\n".join(prior_lines))
        if u_lines:
            sections.append("## Unusual or free-text fields\n" + "\n".join(u_lines))
        if t_notes:
            sections.append("## Truncated\n" + "\n".join(f"- {n}" for n in t_notes))
        sections.append(next_commands)
        return "\n\n".join(sections) + "\n"

    # Fixed truncation order (§5.2): unusual free-text -> abstract/description -> sample groups.
    # Header and experimental factors are never cut.
    cur_desc = proj_desc
    cur_abs = diff_abstract
    cur_groups = list(group_lines)
    cur_unusual = list(unusual_lines)
    cur_trunc = list(truncated_notes)

    rendered = _assemble(cur_desc, cur_abs, cur_groups, hint_lines, cur_unusual, cur_trunc)
    if len(rendered) <= max_chars:
        return rendered

    # 1. Trim unusual free-text entries.
    if cur_unusual:
        omitted = len(cur_unusual)
        cur_unusual = []
        cur_trunc.append(
            f"{omitted} unusual free-text sample field(s) omitted. "
            f"Use: agent-sra samples {acc} --fields accession,text"
        )
        rendered = _assemble(cur_desc, cur_abs, cur_groups, hint_lines, cur_unusual, cur_trunc)
        if len(rendered) <= max_chars:
            return rendered

    # 2. Trim study abstract, then project description.
    if cur_abs:
        omitted_chars = len(cur_abs)
        cur_abs = ""
        cur_trunc.append(
            f"Study abstract omitted ({omitted_chars} chars). Use: agent-sra get {study_accs[0] if study_accs else acc} --fields text"
        )
        rendered = _assemble(cur_desc, cur_abs, cur_groups, hint_lines, cur_unusual, cur_trunc)
        if len(rendered) <= max_chars:
            return rendered

    if len(cur_desc) > 400:
        excess = len(rendered) - max_chars
        keep = max(200, len(cur_desc) - excess - 120)
        omitted_chars = len(cur_desc) - keep
        cur_desc = cur_desc[:keep].rstrip() + "…"
        cur_trunc.append(
            f"Project description truncated ({omitted_chars} chars omitted). Use: agent-sra get {acc} --fields text"
        )
        rendered = _assemble(cur_desc, cur_abs, cur_groups, hint_lines, cur_unusual, cur_trunc)
        if len(rendered) <= max_chars:
            return rendered

    # 3. Trim sample groups list (keep first 10 or fewer to fit).
    if len(cur_groups) > 5:
        keep_n = 5
        omitted_g = len(cur_groups) - keep_n
        cur_groups = cur_groups[:keep_n]
        cur_trunc.append(f"{omitted_g} sample group(s) omitted. Use: agent-sra factors {acc}")
        rendered = _assemble(cur_desc, cur_abs, cur_groups, hint_lines, cur_unusual, cur_trunc)

    return rendered


def render_entity_brief(entity: Entity, *, max_chars: int = 6000) -> str:
    """Compact brief for a single non-project entity (BioSample, Experiment, Study, Run)."""
    title = str(entity.text.get("title") or "").strip()
    heading = f"# {entity.accession} ({entity.type})" + (f" — {title}" if title else "")
    lines = [heading]
    org = entity.structured.get("organism")
    if isinstance(org, dict) and (org.get("name") or org.get("taxid")):
        lines.append(f"organism: {org.get('name', 'unknown')} (taxid {org.get('taxid', '?')})")
    if entity.links:
        link_str = " · ".join(f"{k}: {', '.join(v[:5])}" for k, v in entity.links.items() if v)
        if link_str:
            lines.append(f"links: {link_str}")
    attrs = entity.structured.get("attributes")
    if isinstance(attrs, list) and attrs:
        lines.append("\n## Attributes")
        for a in attrs:
            lines.append(f"- {a.get('key_raw')}: {a.get('value_raw')}")
    desc = str(entity.text.get("description") or entity.text.get("abstract") or "").strip()
    if desc:
        lines.append(f"\n## Description\n{desc}")
    out = "\n".join(lines) + "\n"
    if len(out) > max_chars:
        return (
            out[: max(200, max_chars - 80)].rstrip()
            + f"…\n\n(truncated; use: agent-sra get {entity.accession} --format json)\n"
        )
    return out


def render_search_brief(
    entities: list[Entity],
    *,
    target: str,
    total: int,
    offset: int = 0,
    max_chars: int = 6000,
    include_hints: bool = True,
    warnings: list[str] | None = None,
) -> str:
    """Compact triage list brief for `agent-sra search ... --format brief` (§5.3)."""
    header_lines = [
        f"# Search {target} — showing {len(entities)} of {total}"
        + (f" (offset {offset})" if offset else "")
    ]
    for w in warnings or []:
        header_lines.append(f"> warning: {w}")
    parts: list[str] = ["\n".join(header_lines)]

    if not entities:
        return parts[0] + "\n"

    omitted = 0
    for idx, ent in enumerate(entities):
        title = str(ent.text.get("title") or ent.text.get("name") or "(no title)").strip()
        org = ent.structured.get("organism") or {}
        org_name = org.get("name") if isinstance(org, dict) else None

        meta_bits: list[str] = []
        if org_name:
            meta_bits.append(f"organism: {org_name}")
        for key in ("strategy", "platform", "layout"):
            if ent.structured.get(key):
                meta_bits.append(f"{key}: {ent.structured[key]}")
        if ent.structured.get("run_count") is not None:
            meta_bits.append(f"runs: {ent.structured['run_count']}")
        if ent.structured.get("bases"):
            meta_bits.append(f"bases: {_format_bases(int(ent.structured['bases']))}")
        if ent.structured.get("released"):
            meta_bits.append(f"released: {ent.structured['released']}")
        if ent.structured.get("recall_sources"):
            meta_bits.append("via: " + "+".join(ent.structured["recall_sources"]))

        block_lines = [f"## {ent.accession} — {title}"]
        if meta_bits:
            block_lines.append(" · ".join(meta_bits))

        desc = str(ent.text.get("description") or "").strip()
        if desc:
            snippet = desc if len(desc) <= 260 else desc[:257].rstrip() + "…"
            block_lines.append(snippet)

        if include_hints and ent.hints:
            seen_h: set[tuple[str, str]] = set()
            hint_bits: list[str] = []
            for h in ent.hints:
                h_key = (h.kind, h.label.lower())
                if h_key in seen_h:
                    continue
                seen_h.add(h_key)
                hint_bits.append(f"{h.kind}:{h.label}" + (f'("{h.span}")' if h.span else ""))
                if len(hint_bits) >= 3:
                    break
            block_lines.append("hints: " + " · ".join(hint_bits))

        if ent.prior_verdicts:
            pv = ent.prior_verdicts[0]
            block_lines.append(f'prior: {pv.verdict} — "{pv.reason}"')

        block_lines.append(f"next: `agent-sra brief {ent.accession}`")
        block = "\n".join(block_lines)

        candidate = "\n\n".join(parts + [block]) + "\n"
        if len(candidate) > max_chars and idx > 0:
            omitted = len(entities) - idx
            break
        parts.append(block)

    if omitted > 0:
        parts.append(
            f"## Truncated\n- {omitted} result(s) omitted to fit --max-chars {max_chars}. "
            f"Use: --offset {offset + len(entities) - omitted} or increase --max-chars."
        )
    return "\n\n".join(parts) + "\n"
