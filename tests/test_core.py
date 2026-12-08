"""Offline unit tests for accessions, attribute factorization, and renderers."""

from __future__ import annotations

import json

import pytest

from agent_sra.accessions import entrez_term, parse_accession
from agent_sra.core.factors import (
    canonicalize_key,
    compress_accessions,
    detect_project_hints,
    factorize_samples,
    normalize_text,
)
from agent_sra.core.models import Entity, Envelope, Meta, Provenance, make_query_id
from agent_sra.render.brief import render_project_brief
from agent_sra.render.formats import render_ids, render_json, render_tsv
from agent_sra.sources.entrez import UsageError

PROV = Provenance(fetched_at="2026-12-08T18:00:00Z", cache=True)


def _sample(acc: str, attrs: list[tuple[str, str]], title: str = "", desc: str = "") -> Entity:
    return Entity(
        type="biosample",
        accession=acc,
        structured={
            "organism": {"name": "Mus musculus", "taxid": 10090},
            "attributes": [
                {
                    "key_raw": k,
                    "key": canonicalize_key(k),
                    "value_raw": v,
                    "value": normalize_text(v),
                }
                for k, v in attrs
            ],
        },
        text={"title": title, "description": desc},
        provenance=PROV,
    )


@pytest.mark.parametrize(
    ("raw", "etype", "db"),
    [
        ("PRJNA123456", "bioproject", "bioproject"),
        ("prjeb999", "bioproject", "bioproject"),
        ("SAMN12345678", "biosample", "biosample"),
        ("SAMEA100", "biosample", "biosample"),
        ("SRP300001", "study", "sra"),
        ("ERX444", "experiment", "sra"),
        ("DRS555", "sra_sample", "sra"),
        ("SRR777888", "run", "sra"),
    ],
)
def test_parse_accession_valid(raw: str, etype: str, db: str) -> None:
    parsed = parse_accession(raw)
    assert parsed.entity_type == etype
    assert parsed.entrez_db == db
    assert parsed.accession == raw.upper()
    assert parsed.accession in entrez_term(parsed)


@pytest.mark.parametrize("bad", ["GSE12345", "GSM999", "NOT_AN_ACC", ""])
def test_parse_accession_invalid_or_unsupported(bad: str) -> None:
    with pytest.raises(UsageError) as exc_info:
        parse_accession(bad)
    assert exc_info.value.exit_code == 1


def test_compress_accessions_ranges() -> None:
    accs = ["SAMN00001", "SAMN00002", "SAMN00003", "SAMN00004", "SAMN00010", "SAMN00011"]
    assert compress_accessions(accs) == "SAMN00001–SAMN00004, SAMN00010, SAMN00011"


def test_factorize_samples_and_hints() -> None:
    samples = [
        _sample(
            f"SAMN0000{i}",
            [
                ("Treatment", "APAP 300 mg/kg" if i <= 3 else "saline vehicle"),
                ("Organism_Part", "liver"),
                ("Strain", "C57BL/6J"),
                ("Replicate_ID", f"rep_{i}"),
            ],
            title=f"Liver_rep{i}",
            desc="fasted 16h prior to dosing" if i == 1 else "",
        )
        for i in range(1, 7)
    ]

    analysis = factorize_samples(samples)
    assert analysis.total_samples == 6
    assert [f.factor for f in analysis.factors] == ["treatment"]
    assert analysis.constants == {"tissue": "liver", "genotype": "C57BL/6J"}
    assert "replicate_id" in analysis.identifier_keys
    assert len(analysis.groups) == 2
    assert analysis.groups[0].accession_range in {"SAMN00001–SAMN00003", "SAMN00004–SAMN00006"}
    assert len(analysis.unusual_fields) == 1
    assert analysis.unusual_fields[0].accession == "SAMN00001"

    project = Entity(
        type="bioproject",
        accession="PRJNA123456",
        structured={"organism": {"name": "Mus musculus", "taxid": 10090}, "released": "2024-03-04"},
        text={"title": "Mouse liver response to APAP", "description": "RNA-Seq of treated liver."},
        provenance=PROV,
    )
    exps = [
        Entity(
            type="experiment",
            accession="SRX1",
            structured={"strategy": "RNA-Seq", "platform": "ILLUMINA", "layout": "PAIRED"},
            provenance=PROV,
        ),
        Entity(
            type="experiment",
            accession="SRX2",
            structured={"strategy": "WGS", "platform": "ILLUMINA", "layout": "SINGLE"},
            provenance=PROV,
        ),
    ]
    runs = [
        Entity(
            type="run",
            accession="SRR1",
            structured={"bases": 15_000_000_000, "spots": 50_000_000, "layout": "PAIRED"},
            provenance=PROV,
        )
    ]
    hints = detect_project_hints(project, exps, runs, analysis)
    labels = [h.label for h in hints]
    assert any("control" in lbl for lbl in labels)
    assert any("mixed_strategies" in lbl for lbl in labels)
    assert any("mixed_layouts" in lbl for lbl in labels)

    brief = render_project_brief(
        project,
        studies=[],
        samples=samples,
        experiments=exps,
        runs=runs,
        analysis=analysis,
        hints=hints,
        max_chars=6000,
    )
    assert "# PRJNA123456 — Mouse liver response to APAP" in brief
    assert "| treatment | APAP 300 mg/kg (3) · saline vehicle (3) |" in brief
    assert "constant: genotype=C57BL/6J, tissue=liver" in brief
    assert "fasted 16h prior to dosing" in brief
    assert "## Next commands" in brief


def test_factorize_title_only_fallback() -> None:
    samples = [
        _sample("SAMN1", [("Strain", "WT")], title="Root_Treated_Rep1"),
        _sample("SAMN2", [("Strain", "WT")], title="Root_Control_Rep1"),
    ]
    analysis = factorize_samples(samples)
    assert analysis.factors == []
    assert analysis.sample_titles_fallback == ["Root_Treated_Rep1", "Root_Control_Rep1"]


def test_mimarks_sample_name_fallback_distinct_mixs_and_html_dedupe() -> None:
    s1 = _sample(
        "SAMN1",
        [
            ("env_broad_scale", "ENVO:00009003"),
            ("env_local_scale", "UBERON:0001555"),
            ("env_medium", "ENVO:00002003"),
        ],
        title="MIMARKS Survey related sample from human gut metagenome",
    )
    s1.structured["sample_name"] = "PAR01_T1"
    s2 = _sample(
        "SAMN2",
        [
            ("env_broad_scale", "ENVO:00009003"),
            ("env_local_scale", "UBERON:0001555"),
            ("env_medium", "ENVO:00002003"),
        ],
        title="MIMARKS Survey related sample from human gut metagenome",
    )
    s2.structured["sample_name"] = "PAR01_T2"

    analysis = factorize_samples([s1, s2])
    assert analysis.sample_titles_fallback == ["PAR01_T1", "PAR01_T2"]
    assert set(analysis.constants) == {"env_broad_scale", "env_local_scale", "env_medium"}

    project = Entity(
        type="bioproject",
        accession="PRJNA1566796",
        text={"title": "FMT study", "description": "Line one.\n\nLine two."},
        provenance=PROV,
    )
    study = Entity(
        type="study",
        accession="SRP759080",
        text={"abstract": "Line one.Line two."},
        provenance=PROV,
    )
    brief = render_project_brief(
        project,
        studies=[study],
        samples=[s1, s2],
        experiments=[],
        runs=[],
        analysis=analysis,
        hints=[],
    )
    assert "## Study abstract" not in brief
    assert "- PAR01_T1" in brief
    assert "constant: env_broad_scale=ENVO:00009003" in brief


def test_brief_truncation_keeps_header_and_factors() -> None:
    samples = [
        _sample("SAMN001", [("treatment", "drug")], desc="rare detail " + "x" * 300),
        _sample("SAMN002", [("treatment", "vehicle")]),
    ]
    analysis = factorize_samples(samples)
    project = Entity(
        type="bioproject",
        accession="PRJNA555",
        structured={"organism": {"name": "Homo sapiens", "taxid": 9606}},
        text={"title": "Long project", "description": "Long text. " * 200},
        provenance=PROV,
    )
    study = Entity(
        type="study",
        accession="SRP555",
        text={"abstract": "Different long study abstract. " * 80},
        provenance=PROV,
    )
    brief = render_project_brief(
        project,
        studies=[study],
        samples=samples,
        experiments=[],
        runs=[],
        analysis=analysis,
        hints=[],
        max_chars=900,
    )
    assert "# PRJNA555 — Long project" in brief
    assert "| treatment | drug (1) · vehicle (1) |" in brief
    assert "## Truncated" in brief


def test_json_projection_truncation_and_tsv_ids() -> None:
    sample = _sample("SAMN1", [("tissue", "liver")], title="T1", desc="A" * 200)
    env = Envelope(
        meta=Meta(
            query={"command": "get"},
            query_id=make_query_id({"command": "get"}),
            fetched_at=PROV.fetched_at,
            total=1,
            returned=1,
        ),
        results=[sample],
    )
    rendered = render_json(env, fields=["accession", "attributes", "text"], max_chars=20)
    parsed = json.loads(rendered)
    assert parsed["results"][0]["accession"] == "SAMN1"
    assert parsed["results"][0]["text"]["description"].endswith("[truncated]")
    assert len(parsed["results"][0]["attributes"]) == 1

    tsv = render_tsv([sample], fields=["accession", "organism"])
    assert tsv.splitlines() == ["accession\torganism", "SAMN1\tMus musculus"]
    assert render_ids([sample]) == "SAMN1\n"
