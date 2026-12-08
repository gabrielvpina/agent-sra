"""Structured and human output formatters: json, table, tsv, ids, and error envelopes."""

from __future__ import annotations

import csv
import io
import json
from typing import Any

from rich.console import Console
from rich.table import Table

from agent_sra.core.models import Annotation, Entity, Envelope, FactorAnalysis


def _project_entity(entity_dict: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    """Project requested top-level or dot-path fields (plus shorthand 'attributes')."""
    out: dict[str, Any] = {}
    for field in fields:
        f = field.strip()
        if not f:
            continue
        if f == "attributes" and "attributes" in entity_dict.get("structured", {}):
            out["attributes"] = entity_dict["structured"]["attributes"]
            continue
        if "." in f:
            cur: Any = entity_dict
            for part in f.split("."):
                cur = cur.get(part) if isinstance(cur, dict) else None
                if cur is None:
                    break
            out[f] = cur
        elif f in entity_dict:
            out[f] = entity_dict[f]
    return out


def _truncate_text_fields(entity_dict: dict[str, Any], max_chars: int) -> None:
    text_block = entity_dict.get("text")
    if not isinstance(text_block, dict):
        return
    for key, val in list(text_block.items()):
        if isinstance(val, str) and len(val) > max_chars:
            text_block[key] = val[:max_chars].rstrip() + "… [truncated]"


def render_json(
    envelope: Envelope,
    *,
    fields: list[str] | None = None,
    max_chars: int | None = None,
    include_hints: bool = True,
) -> str:
    payload = envelope.model_dump(mode="json", exclude_none=True)
    processed: list[dict[str, Any]] = []
    for item in payload["results"]:
        if not include_hints:
            item.pop("hints", None)
        if not item.get("prior_verdicts"):
            item.pop("prior_verdicts", None)
        if max_chars is not None and max_chars > 0:
            _truncate_text_fields(item, max_chars)
        if fields:
            item = _project_entity(item, fields)
        processed.append(item)
    payload["results"] = processed
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def _flatten_entity(entity: Entity) -> dict[str, str]:
    org = entity.structured.get("organism") or {}
    attrs = entity.structured.get("attributes") or []
    attrs_str = "; ".join(f"{a.get('key_raw')}={a.get('value_raw')}" for a in attrs)
    return {
        "accession": entity.accession,
        "type": entity.type,
        "title": str(entity.text.get("title") or ""),
        "organism": str(org.get("name") or "") if isinstance(org, dict) else "",
        "strategy": str(entity.structured.get("strategy") or ""),
        "platform": str(entity.structured.get("platform") or ""),
        "layout": str(entity.structured.get("layout") or ""),
        "bases": str(entity.structured.get("bases") or ""),
        "spots": str(entity.structured.get("spots") or ""),
        "released": str(entity.structured.get("released") or ""),
        "attributes": attrs_str,
    }


def _default_columns(entities: list[Entity]) -> list[str]:
    if not entities:
        return ["accession", "type", "title"]
    etype = entities[0].type
    if etype == "run":
        return ["accession", "strategy", "platform", "layout", "spots", "bases", "released"]
    if etype == "experiment":
        return ["accession", "strategy", "platform", "layout", "title"]
    if etype in ("biosample", "sra_sample"):
        return ["accession", "organism", "title", "attributes"]
    return ["accession", "type", "organism", "released", "title"]


def render_tsv(entities: list[Entity], *, fields: list[str] | None = None) -> str:
    cols = [f.strip() for f in fields if f.strip()] if fields else _default_columns(entities)
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter="\t", lineterminator="\n")
    writer.writerow(cols)
    for entity in entities:
        flat = _flatten_entity(entity)
        writer.writerow([flat.get(c, "") for c in cols])
    return buf.getvalue()


def render_ids(entities: list[Entity]) -> str:
    return "\n".join(e.accession for e in entities) + ("\n" if entities else "")


def render_table(entities: list[Entity], *, title: str | None = None) -> str:
    cols = _default_columns(entities)
    table = Table(title=title, show_lines=False)
    for col in cols:
        table.add_column(col, overflow="fold")
    for entity in entities:
        flat = _flatten_entity(entity)
        row = [
            (flat.get(c, "")[:120] + "…") if len(flat.get(c, "")) > 120 else flat.get(c, "")
            for c in cols
        ]
        table.add_row(*row)
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=120)
    console.print(table)
    return buf.getvalue()


def render_factors_markdown(accession: str, analysis: FactorAnalysis) -> str:
    lines = [f"# Factors — {accession} ({analysis.total_samples} samples)"]
    if analysis.factors:
        lines.append("\n| factor | values (n) |")
        lines.append("|---|---|")
        for row in analysis.factors:
            vals = " · ".join(f"{fv.value_raw} ({fv.count})" for fv in row.values)
            lines.append(f"| {row.factor} | {vals} |")
    if analysis.constants:
        lines.append(
            "\nconstant: " + ", ".join(f"{k}={v}" for k, v in sorted(analysis.constants.items()))
        )
    if analysis.groups:
        lines.append("\n## Sample groups")
        for g in analysis.groups:
            f_str = " · ".join(f"{k}={v}" for k, v in g.factors.items())
            lines.append(f"- {g.group_id} ({g.count}): {f_str} → {g.accession_range}")
    if analysis.sample_titles_fallback:
        lines.append("\n## Sample titles (no varying attributes)")
        for t in analysis.sample_titles_fallback[:20]:
            lines.append(f"- {t}")
    return "\n".join(lines) + "\n"


def render_error_json(code: str, message: str, hint: str) -> str:
    return json.dumps(
        {"error": {"code": code, "message": message, "hint": hint}}, ensure_ascii=False
    )


def render_annotations_tsv(annotations: list[Annotation]) -> str:
    cols = [
        "id",
        "accession",
        "verdict",
        "scope",
        "reason",
        "quote",
        "query_id",
        "agent",
        "created_at",
    ]
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter="\t", lineterminator="\n")
    writer.writerow(cols)
    for a in annotations:
        writer.writerow(
            [
                a.id or "",
                a.accession,
                a.verdict,
                a.scope,
                a.reason,
                a.quote,
                a.query_id or "",
                a.agent or "",
                a.created_at,
            ]
        )
    return buf.getvalue()


def render_annotations_table(annotations: list[Annotation]) -> str:
    table = Table(show_lines=False)
    for col in ("accession", "verdict", "scope", "reason", "quote", "created_at"):
        table.add_column(col, overflow="fold")
    for a in annotations:
        table.add_row(a.accession, a.verdict, a.scope, a.reason, a.quote, a.created_at[:10])
    buf = io.StringIO()
    Console(file=buf, force_terminal=False, width=120).print(table)
    return buf.getvalue()
