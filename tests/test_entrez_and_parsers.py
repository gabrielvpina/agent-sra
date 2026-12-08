"""Offline tests for SQLite cache, Entrez client (retry, POST batching, secrets), and safe XML parsers."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from agent_sra.config import Config
from agent_sra.core.models import Provenance
from agent_sra.sources.entrez import EntrezClient, RateLimitError, make_cache_key
from agent_sra.sources.parsers import (
    parse_bioproject_xml,
    parse_biosample_xml,
    parse_sra_esummary,
    parse_sra_xml,
)
from agent_sra.storage.sqlite import CacheDB

PROV = Provenance(fetched_at="2026-12-08T18:00:00Z", cache=False)


def _make_config(tmp_path: Path, api_key: str | None = "SECRET_KEY_123") -> Config:
    return Config(
        email="tester@example.com",
        api_key=api_key,
        cache_path=tmp_path / "cache.db",
        default_format=None,
    )


def test_cache_ttl_and_api_key_never_stored_or_traced(tmp_path: Path) -> None:
    key1 = make_cache_key("esearch.fcgi", {"db": "sra", "term": "test", "api_key": "AAA"})
    key2 = make_cache_key("esearch.fcgi", {"db": "sra", "term": "test", "api_key": "BBB"})
    assert key1 == key2

    db = CacheDB(tmp_path / "cache.db")
    try:
        db.put("k1", "esearch.fcgi", b'{"ok":true}', ttl_s=60, now=1000.0)
        assert db.get("k1", now=1050.0) is not None
        assert db.get("k1", now=1061.0) is None
        stats = db.stats(now=1061.0)
        assert stats.entries == 1
        assert stats.expired == 1
        assert db.clear() == 1
        assert db.stats().entries == 0
    finally:
        db.close()


def test_entrez_retry_respects_retry_after_and_strips_api_key(tmp_path: Path) -> None:
    calls = 0
    slept: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.method == "POST"
        assert "api_key=SECRET_KEY_123" in request.content.decode("utf-8")
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        body = json.dumps({"esearchresult": {"count": "1", "idlist": ["12345"]}}).encode()
        return httpx.Response(200, content=body)

    cfg = _make_config(tmp_path)
    db = CacheDB(cfg.cache_path)
    try:
        with EntrezClient(
            cfg,
            db,
            transport=httpx.MockTransport(handler),
            sleep_fn=slept.append,
        ) as client:
            ids, count, res = client.esearch("bioproject", "PRJNA123456[PRJA]")
            assert ids == ["12345"]
            assert count == 1
            assert res.from_cache is False
            assert slept == [2.0]
            # Second call hits cache without hitting network.
            ids2, _, res2 = client.esearch("bioproject", "PRJNA123456[PRJA]")
            assert ids2 == ["12345"]
            assert res2.from_cache is True
            assert calls == 2
            # Ensure api_key never leaked into trace or SQLite.
            assert "SECRET_KEY_123" not in json.dumps(client.trace)
            raw_db = cfg.cache_path.read_bytes()
            assert b"SECRET_KEY_123" not in raw_db
    finally:
        db.close()


def test_entrez_persistent_429_raises_rate_limit(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    db = CacheDB(cfg.cache_path)
    try:
        with EntrezClient(
            cfg,
            db,
            transport=httpx.MockTransport(lambda _r: httpx.Response(429)),
            max_retries=1,
            sleep_fn=lambda _s: None,
        ) as client:
            with pytest.raises(RateLimitError) as exc_info:
                client.esearch("sra", "RNA-Seq")
            assert exc_info.value.exit_code == 4
    finally:
        db.close()


def test_entrez_elink_batches_post_requests(tmp_path: Path) -> None:
    batch_sizes: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        form = dict(p.split("=", 1) for p in request.content.decode().split("&"))
        ids = form["id"].split("%2C")
        batch_sizes.append(len(ids))
        payload = {"linksets": [{"linksetdbs": [{"links": [f"L{len(batch_sizes)}"]}]}]}
        return httpx.Response(200, content=json.dumps(payload).encode())

    cfg = _make_config(tmp_path, api_key=None)
    db = CacheDB(cfg.cache_path)
    try:
        with EntrezClient(
            cfg,
            db,
            transport=httpx.MockTransport(handler),
            sleep_fn=lambda _s: None,
        ) as client:
            linked = client.elink("bioproject", "biosample", [str(i) for i in range(250)])
            assert batch_sizes == [200, 50]
            assert linked == ["L1", "L2"]
    finally:
        db.close()


def test_parsers_bioproject_biosample_sra_and_xxe_safety() -> None:
    bp_xml = b"""<?xml version="1.0"?>
    <!DOCTYPE RecordSet [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>
    <RecordSet>
      <DocumentSummary>
        <Project>
          <ProjectID><ArchiveID accession="PRJNA123456"/></ProjectID>
          <ProjectDescr>
            <Title>Umbrella study &xxe;</Title>
            <Description>Top-level study description</Description>
            <Publication id="34567890"/>
          </ProjectDescr>
          <ProjectType>
            <ProjectTypeTopAdmin subtype="eUmbrella"/>
            <ProjectDataTypeSet><DataType>Transcriptome or Gene expression</DataType></ProjectDataTypeSet>
          </ProjectType>
          <Organism taxID="9606"><OrganismName>Homo sapiens</OrganismName></Organism>
        </Project>
        <ProjectLinks>
          <Link><Hierarchical><MemberID accession="PRJNA999001"/></Hierarchical></Link>
        </ProjectLinks>
      </DocumentSummary>
    </RecordSet>"""

    bps = parse_bioproject_xml(bp_xml, PROV)
    assert len(bps) == 1
    bp = bps[0]
    assert bp.accession == "PRJNA123456"
    assert bp.structured["is_umbrella"] is True
    assert bp.links["pmid"] == ["34567890"]
    assert bp.links["subprojects"] == ["PRJNA999001"]
    assert any(h.label == "umbrella_project" for h in bp.hints)
    assert "root:x:0:0" not in bp.text["title"]

    bs_xml = b"""<BioSampleSet>
      <BioSample accession="SAMN111">
        <Ids>
          <Id db="SRA">SRS111</Id>
          <Id db_label="Sample name">liver_ctrl_1</Id>
        </Ids>
        <Description>
          <Title>Liver control 1</Title>
          <Organism taxonomy_id="10090" taxonomy_name="Mus musculus"/>
          <Comment><Paragraph>Fasted overnight</Paragraph></Comment>
        </Description>
        <Package>Model.organism.animal.1.0</Package>
        <Attributes>
          <Attribute attribute_name="Treatment" harmonized_name="treatment">Saline</Attribute>
          <Attribute attribute_name="Organism_Part">Liver</Attribute>
        </Attributes>
        <Links><Link type="entrez" target="bioproject" label="PRJNA123456">123456</Link></Links>
      </BioSample>
    </BioSampleSet>"""

    bss = parse_biosample_xml(bs_xml, PROV)
    assert len(bss) == 1
    assert bss[0].structured["attributes"][0]["key"] == "treatment"
    assert bss[0].structured["attributes"][0]["value_raw"] == "Saline"
    assert bss[0].structured["attributes"][1]["key"] == "tissue"
    assert bss[0].links["sra_sample"] == ["SRS111"]

    summaries = {
        "9001": {
            "createdate": "2024/03/04",
            "expxml": (
                '<Summary><Title>Exp 1</Title><Platform instrument_model="NovaSeq 6000">ILLUMINA</Platform></Summary>'
                "<Library_descriptor><LIBRARY_STRATEGY>RNA-Seq</LIBRARY_STRATEGY>"
                "<LIBRARY_SOURCE>TRANSCRIPTOMIC</LIBRARY_SOURCE><LIBRARY_SELECTION>PolyA</LIBRARY_SELECTION>"
                "<LIBRARY_LAYOUT><PAIRED/></LIBRARY_LAYOUT></Library_descriptor>"
                '<Study acc="SRP300001"/><Bioproject>PRJNA123456</Bioproject>'
                '<Biosample>SAMN111</Biosample><Sample acc="SRS111"/>'
                '<Experiment acc="SRX111"/>'
            ),
            "runs": '<Run acc="SRR111" total_spots="1000" total_bases="300000"/>',
        }
    }
    exps, runs = parse_sra_esummary(summaries, PROV)
    assert len(exps) == 1 and exps[0].accession == "SRX111"
    assert exps[0].structured["strategy"] == "RNA-Seq"
    assert len(runs) == 1 and runs[0].accession == "SRR111"
    assert runs[0].structured["bases"] == 300000

    sra_xml = b"""<EXPERIMENT_PACKAGE_SET>
      <EXPERIMENT_PACKAGE>
        <EXPERIMENT accession="SRX111">
          <TITLE>Exp 1</TITLE>
          <DESIGN>
            <DESIGN_DESCRIPTION>PolyA library</DESIGN_DESCRIPTION>
            <LIBRARY_DESCRIPTOR>
              <LIBRARY_STRATEGY>RNA-Seq</LIBRARY_STRATEGY>
              <LIBRARY_SOURCE>TRANSCRIPTOMIC</LIBRARY_SOURCE>
              <LIBRARY_SELECTION>PolyA</LIBRARY_SELECTION>
              <LIBRARY_LAYOUT><PAIRED/></LIBRARY_LAYOUT>
            </LIBRARY_DESCRIPTOR>
          </DESIGN>
          <PLATFORM><ILLUMINA><INSTRUMENT_MODEL>NovaSeq 6000</INSTRUMENT_MODEL></ILLUMINA></PLATFORM>
        </EXPERIMENT>
        <STUDY accession="SRP300001">
          <IDENTIFIERS><EXTERNAL_ID namespace="BioProject">PRJNA123456</EXTERNAL_ID></IDENTIFIERS>
          <DESCRIPTOR>
            <STUDY_TITLE>Study 1</STUDY_TITLE>
            <STUDY_ABSTRACT>Distinct abstract text</STUDY_ABSTRACT>
          </DESCRIPTOR>
          <STUDY_LINKS><STUDY_LINK><XREF_LINK><DB>pubmed</DB><ID>998877</ID></XREF_LINK></STUDY_LINK></STUDY_LINKS>
        </STUDY>
        <SAMPLE accession="SRS111">
          <IDENTIFIERS><EXTERNAL_ID namespace="BioSample">SAMN111</EXTERNAL_ID></IDENTIFIERS>
          <TITLE>Sample 1</TITLE>
          <SAMPLE_NAME><TAXON_ID>10090</TAXON_ID><SCIENTIFIC_NAME>Mus musculus</SCIENTIFIC_NAME></SAMPLE_NAME>
        </SAMPLE>
        <RUN_SET><RUN accession="SRR111" total_spots="1000" total_bases="300000" published="2024-03-04 00:00:00"/></RUN_SET>
      </EXPERIMENT_PACKAGE>
    </EXPERIMENT_PACKAGE_SET>"""
    parsed_sra = parse_sra_xml(sra_xml, PROV)
    assert parsed_sra["studies"][0].text["abstract"] == "Distinct abstract text"
    assert parsed_sra["studies"][0].links["pmid"] == ["998877"]
    assert parsed_sra["runs"][0].accession == "SRR111"
