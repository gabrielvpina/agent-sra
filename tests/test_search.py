"""Offline tests for M2 query builder, literal-span hints, multi-DB search, and CLI search contract."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from typer.testing import CliRunner

from agent_sra import cli
from agent_sra.core.factors import canonicalize_key, normalize_text
from agent_sra.core.hints import filter_by_hint_strength, match_query_hints, rank_entities
from agent_sra.core.models import Entity, Provenance
from agent_sra.core.query import (
    SearchParams,
    build_entrez_query,
    parse_any_terms,
    parse_attr_filters,
    validate_date,
)
from agent_sra.sources.entrez import EntrezClient, UsageError

runner = CliRunner()
PROV = Provenance(fetched_at="2026-12-08T18:00:00Z", cache=True)


def test_build_entrez_query_all_filters_and_validation() -> None:
    params = SearchParams(
        species="Mus musculus",
        keywords=("liver",),
        any_terms=parse_any_terms(["acetaminophen,paracetamol,APAP"]),
        excludes=("cancer",),
        attrs=parse_attr_filters(["tissue=liver"]),
        strategy="RNA-Seq",
        library_source="TRANSCRIPTOMIC",
        platform="ILLUMINA",
        layout="paired",
        since=validate_date("2024-01-01", "--since"),
        until=validate_date("2026-01-01", "--until"),
    )
    sra_q = build_entrez_query(params, db="sra", resolved_taxid=10090)
    assert "txid10090[Organism:exp]" in sra_q
    assert "(acetaminophen[All Fields] OR paracetamol[All Fields] OR APAP[All Fields])" in sra_q
    assert "RNA-Seq[Strategy]" in sra_q
    assert "PAIRED[Layout]" in sra_q
    assert "NOT cancer[All Fields]" in sra_q
    assert '"2024/01/01"[PDAT]' in sra_q

    bp_q = build_entrez_query(params, db="bioproject", resolved_taxid=10090)
    assert "[Strategy]" not in bp_q
    assert '"2024/01/01"[Publication Date]' in bp_q

    with pytest.raises(UsageError):
        build_entrez_query(SearchParams(), db="sra")
    with pytest.raises(UsageError):
        parse_attr_filters(["missing_equals"])
    with pytest.raises(UsageError):
        validate_date("2024/01/01", "--since")


def test_hints_literal_span_and_ranking() -> None:
    sample_strong = Entity(
        type="biosample",
        accession="SAMN002",
        structured={
            "attributes": [
                {
                    "key_raw": "Treatment",
                    "key": canonicalize_key("Treatment"),
                    "value_raw": "Acetaminophen 300 mg/kg",
                    "value": normalize_text("Acetaminophen 300 mg/kg"),
                }
            ]
        },
        text={"title": "Liver sample"},
        provenance=PROV,
    )
    sample_weak = Entity(
        type="bioproject",
        accession="PRJNA001",
        text={"title": "Study mentioning paracetamol toxicity"},
        provenance=PROV,
    )
    sample_negative = Entity(
        type="biosample",
        accession="SAMN003",
        text={"title": "Unrelated control sample"},
        provenance=PROV,
    )

    terms = ["acetaminophen", "paracetamol"]
    for ent in (sample_strong, sample_weak, sample_negative):
        ent.hints = match_query_hints(
            ent, terms=terms, attr_filters=[("treatment", "acetaminophen")]
        )

    # Span MUST exist literally in the cited field.
    assert any(
        h.strength == "strong" and h.span == "Acetaminophen" and h.span in "Acetaminophen 300 mg/kg"
        for h in sample_strong.hints
    )
    assert any(h.strength == "weak" and h.span == "paracetamol" for h in sample_weak.hints)
    assert sample_negative.hints == []

    ranked = rank_entities([sample_negative, sample_weak, sample_strong])
    assert [e.accession for e in ranked] == ["SAMN002", "PRJNA001", "SAMN003"]
    assert [e.accession for e in filter_by_hint_strength(ranked, "strong")] == ["SAMN002"]


BP_XML_TWO = b"""<RecordSet>
  <DocumentSummary>
    <Project>
      <ProjectID><ArchiveID id="101" accession="PRJNA101"/></ProjectID>
      <ProjectDescr>
        <Title>Mouse liver APAP RNA-Seq</Title>
        <Description>Transcriptomic profiling of mouse liver under acetaminophen.</Description>
      </ProjectDescr>
      <Organism taxID="10090"><OrganismName>Mus musculus</OrganismName></Organism>
    </Project>
  </DocumentSummary>
  <DocumentSummary>
    <Project>
      <ProjectID><ArchiveID id="102" accession="PRJNA102"/></ProjectID>
      <ProjectDescr>
        <Title>Mouse liver baseline study</Title>
        <Description>Control atlas without drug treatment.</Description>
      </ProjectDescr>
      <Organism taxID="10090"><OrganismName>Mus musculus</OrganismName></Organism>
    </Project>
  </DocumentSummary>
</RecordSet>"""

SRA_SUM_SEARCH = {
    "result": {
        "uids": ["9001", "9002"],
        "9001": {
            "createdate": "2024/05/01",
            "expxml": (
                '<Summary><Title>Liver APAP rep1</Title><Platform instrument_model="NovaSeq">ILLUMINA</Platform></Summary>'
                "<Library_descriptor><LIBRARY_STRATEGY>RNA-Seq</LIBRARY_STRATEGY>"
                "<LIBRARY_SOURCE>TRANSCRIPTOMIC</LIBRARY_SOURCE><LIBRARY_LAYOUT><PAIRED/></LIBRARY_LAYOUT></Library_descriptor>"
                '<Study acc="SRP101"/><Bioproject>PRJNA101</Bioproject><Experiment acc="SRX101"/>'
            ),
            "runs": '<Run acc="SRR101" total_spots="100" total_bases="5000000000"/>'
            '<Run acc="SRR102" total_spots="100" total_bases="5000000000"/>',
        },
        "9002": {
            "createdate": "2024/05/02",
            "expxml": (
                '<Summary><Title>Liver ctrl</Title><Platform instrument_model="NovaSeq">ILLUMINA</Platform></Summary>'
                "<Library_descriptor><LIBRARY_STRATEGY>RNA-Seq</LIBRARY_STRATEGY>"
                "<LIBRARY_SOURCE>TRANSCRIPTOMIC</LIBRARY_SOURCE><LIBRARY_LAYOUT><PAIRED/></LIBRARY_LAYOUT></Library_descriptor>"
                '<Study acc="SRP102"/><Bioproject>PRJNA102</Bioproject><Experiment acc="SRX102"/>'
            ),
            "runs": '<Run acc="SRR201" total_spots="50" total_bases="100000000"/>',
        },
    }
}


def _search_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        db = form.get("db", "")
        term = form.get("term", "")

        if endpoint == "esearch.fcgi":
            if db == "taxonomy":
                return httpx.Response(
                    200, json={"esearchresult": {"count": "1", "idlist": ["10090"]}}
                )
            if "NO_MATCH_TERM" in term:
                return httpx.Response(200, json={"esearchresult": {"count": "0", "idlist": []}})
            if db == "sra":
                return httpx.Response(
                    200, json={"esearchresult": {"count": "2", "idlist": ["9001", "9002"]}}
                )
            if db == "bioproject":
                return httpx.Response(
                    200, json={"esearchresult": {"count": "2", "idlist": ["101", "102"]}}
                )
            if db == "biosample":
                return httpx.Response(
                    200, json={"esearchresult": {"count": "1", "idlist": ["501"]}}
                )

        if endpoint == "elink.fcgi":
            return httpx.Response(200, json={"linksets": [{"linksetdbs": [{"links": ["101"]}]}]})

        if endpoint == "esummary.fcgi":
            return httpx.Response(200, json=SRA_SUM_SEARCH)

        if endpoint == "efetch.fcgi" and db == "bioproject":
            return httpx.Response(200, content=BP_XML_TWO)

        return httpx.Response(404)

    return httpx.MockTransport(handler)


def test_cli_search_sra_anchored_multidb_and_empty_zero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT_SRA_CACHE", str(tmp_path / "cache.db"))
    monkeypatch.setattr(
        cli,
        "_client_factory",
        lambda cfg, db: EntrezClient(
            cfg, db, transport=_search_transport(), max_retries=0, sleep_fn=lambda _s: None
        ),
    )

    # 1. SRA-anchored search with --min-runs 2 filters down to PRJNA101 only.
    res_sra = runner.invoke(
        cli.app,
        [
            "search",
            "projects",
            "--species",
            "Mus musculus",
            "-k",
            "liver",
            "--any-term",
            "acetaminophen,APAP",
            "--strategy",
            "RNA-Seq",
            "--min-runs",
            "2",
            "--format",
            "brief",
        ],
    )
    assert res_sra.exit_code == 0
    assert "PRJNA101" in res_sra.stdout
    assert "PRJNA102" not in res_sra.stdout
    assert "runs: 2" in res_sra.stdout
    assert "next: `agent-sra brief PRJNA101`" in res_sra.stdout

    # 2. Multi-DB search (no SRA filters) unions bioproject + biosample + sra.
    res_multi = runner.invoke(
        cli.app,
        [
            "search",
            "projects",
            "-k",
            "liver",
            "--any-term",
            "acetaminophen,APAP",
            "--format",
            "json",
        ],
    )
    assert res_multi.exit_code == 0
    data = json.loads(res_multi.stdout)
    assert data["meta"]["recall_caps"] == {"bioproject": 500, "biosample": 500, "sra": 500}
    assert data["results"][0]["accession"] == "PRJNA101"

    # 3. Empty search MUST exit with code 0 (never break agent runners) and provide warning.
    res_empty = runner.invoke(
        cli.app,
        ["search", "projects", "-k", "NO_MATCH_TERM", "--format", "json"],
    )
    assert res_empty.exit_code == 0
    empty_data = json.loads(res_empty.stdout)
    assert empty_data["results"] == []
    assert empty_data["warnings"]
