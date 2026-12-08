"""End-to-end offline CLI contract tests (exit codes, JSON stderr errors, brief, partial failure)."""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from typer.testing import CliRunner

from agent_sra import cli
from agent_sra.sources.entrez import EntrezClient

runner = CliRunner()

BP_XML = b"""<RecordSet>
  <DocumentSummary>
    <Project>
      <ProjectID><ArchiveID accession="PRJNA123456"/></ProjectID>
      <ProjectDescr>
        <Title>Mouse liver transcriptomics</Title>
        <Description>RNA-Seq of mouse liver treated with APAP vs vehicle.</Description>
      </ProjectDescr>
      <Organism taxID="10090"><OrganismName>Mus musculus</OrganismName></Organism>
    </Project>
  </DocumentSummary>
</RecordSet>"""

BS_XML = b"""<BioSampleSet>
  <BioSample accession="SAMN00001">
    <Description><Title>APAP_1</Title><Organism taxonomy_id="10090" taxonomy_name="Mus musculus"/></Description>
    <Attributes>
      <Attribute attribute_name="treatment">APAP 300 mg/kg</Attribute>
      <Attribute attribute_name="tissue">liver</Attribute>
    </Attributes>
  </BioSample>
  <BioSample accession="SAMN00002">
    <Description><Title>CTRL_1</Title><Organism taxonomy_id="10090" taxonomy_name="Mus musculus"/></Description>
    <Attributes>
      <Attribute attribute_name="treatment">saline vehicle</Attribute>
      <Attribute attribute_name="tissue">liver</Attribute>
    </Attributes>
  </BioSample>
</BioSampleSet>"""

SRA_SUMMARY = {
    "result": {
        "uids": ["9001"],
        "9001": {
            "createdate": "2024/03/04",
            "expxml": (
                '<Summary><Title>Liver APAP</Title><Platform instrument_model="NovaSeq 6000">ILLUMINA</Platform></Summary>'
                "<Library_descriptor><LIBRARY_STRATEGY>RNA-Seq</LIBRARY_STRATEGY>"
                "<LIBRARY_SOURCE>TRANSCRIPTOMIC</LIBRARY_SOURCE><LIBRARY_SELECTION>PolyA</LIBRARY_SELECTION>"
                "<LIBRARY_LAYOUT><PAIRED/></LIBRARY_LAYOUT></Library_descriptor>"
                '<Study acc="SRP300001"/><Bioproject>PRJNA123456</Bioproject>'
                '<Biosample>SAMN00001</Biosample><Experiment acc="SRX111"/>'
            ),
            "runs": '<Run acc="SRR111" total_spots="1000" total_bases="500000000"/>',
        },
    }
}

SRA_XML = b"""<EXPERIMENT_PACKAGE_SET>
  <EXPERIMENT_PACKAGE>
    <EXPERIMENT accession="SRX111"><TITLE>Liver APAP</TITLE></EXPERIMENT>
    <STUDY accession="SRP300001">
      <DESCRIPTOR><STUDY_TITLE>Mouse liver</STUDY_TITLE><STUDY_ABSTRACT>RNA-Seq of mouse liver treated with APAP vs vehicle.</STUDY_ABSTRACT></DESCRIPTOR>
    </STUDY>
    <RUN_SET><RUN accession="SRR111" total_spots="1000" total_bases="500000000"/></RUN_SET>
  </EXPERIMENT_PACKAGE>
</EXPERIMENT_PACKAGE_SET>"""


def _mock_transport(*, fail_biosample: bool = False) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        endpoint = request.url.path.rsplit("/", 1)[-1]
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}

        if endpoint == "esearch.fcgi":
            term = form.get("term", "")
            if "PRJNA999999999" in term:
                return httpx.Response(200, json={"esearchresult": {"count": "0", "idlist": []}})
            return httpx.Response(200, json={"esearchresult": {"count": "1", "idlist": ["123456"]}})

        if endpoint == "elink.fcgi":
            target = form.get("db")
            if target == "biosample":
                if fail_biosample:
                    return httpx.Response(500)
                return httpx.Response(
                    200, json={"linksets": [{"linksetdbs": [{"links": ["1", "2"]}]}]}
                )
            if target == "sra":
                return httpx.Response(
                    200, json={"linksets": [{"linksetdbs": [{"links": ["9001"]}]}]}
                )

        if endpoint == "efetch.fcgi":
            db = form.get("db")
            if db == "bioproject":
                return httpx.Response(200, content=BP_XML)
            if db == "biosample":
                return httpx.Response(200, content=BS_XML)
            if db == "sra":
                return httpx.Response(200, content=SRA_XML)

        if endpoint == "esummary.fcgi":
            return httpx.Response(200, json=SRA_SUMMARY)

        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache_file = tmp_path / "cache.db"
    monkeypatch.setenv("AGENT_SRA_CACHE", str(cache_file))
    monkeypatch.setenv("NCBI_EMAIL", "agent@example.com")
    monkeypatch.delenv("NCBI_API_KEY", raising=False)
    monkeypatch.setattr(
        cli,
        "_client_factory",
        lambda cfg, db: EntrezClient(
            cfg, db, transport=_mock_transport(), max_retries=0, sleep_fn=lambda _s: None
        ),
    )
    return cache_file


def test_version_config_and_cache_commands(isolated_env: Path) -> None:
    res = runner.invoke(cli.app, ["version", "--format", "json"])
    assert res.exit_code == 0
    assert json.loads(res.stdout)["tool"] == "agent-sra"

    res_cfg = runner.invoke(cli.app, ["config", "check", "--format", "json"])
    assert res_cfg.exit_code == 0
    cfg_data = json.loads(res_cfg.stdout)
    assert cfg_data["email_set"] is True
    assert cfg_data["rate_limit_rps"] == 3.0

    res_cache = runner.invoke(cli.app, ["cache", "info", "--format", "json"])
    assert res_cache.exit_code == 0
    assert json.loads(res_cache.stdout)["entries"] == 0


def test_get_brief_factors_samples_runs(isolated_env: Path) -> None:
    res_get = runner.invoke(cli.app, ["get", "PRJNA123456", "--format", "json", "--explain"])
    assert res_get.exit_code == 0
    env = json.loads(res_get.stdout)
    assert env["results"][0]["accession"] == "PRJNA123456"
    assert env["meta"]["explain"]

    res_brief = runner.invoke(cli.app, ["brief", "PRJNA123456"])
    assert res_brief.exit_code == 0
    assert "# PRJNA123456 — Mouse liver transcriptomics" in res_brief.stdout
    assert "| treatment | APAP 300 mg/kg (1) · saline vehicle (1) |" in res_brief.stdout
    assert "constant: tissue=liver" in res_brief.stdout

    res_factors = runner.invoke(cli.app, ["factors", "PRJNA123456", "--format", "brief"])
    assert res_factors.exit_code == 0
    assert "APAP 300 mg/kg (1)" in res_factors.stdout

    res_samples = runner.invoke(cli.app, ["samples", "PRJNA123456", "--format", "ids"])
    assert res_samples.exit_code == 0
    assert res_samples.stdout.splitlines() == ["SAMN00001", "SAMN00002"]

    res_runs = runner.invoke(
        cli.app, ["runs", "PRJNA123456", "--layout", "PAIRED", "--format", "tsv"]
    )
    assert res_runs.exit_code == 0
    assert "SRR111" in res_runs.stdout


def test_error_exit_codes_and_partial_failure(
    isolated_env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = runner.invoke(cli.app, ["get", "INVALID_ID", "--format", "json"])
    assert bad.exit_code == 1
    assert json.loads(bad.stderr)["error"]["code"] == "usage_error"

    missing = runner.invoke(cli.app, ["get", "PRJNA999999999", "--format", "json"])
    assert missing.exit_code == 2
    assert json.loads(missing.stderr)["error"]["code"] == "not_found"

    # Partial failure: BioProject loads, BioSample fails -> exit code 5 with partial output.
    monkeypatch.setattr(
        cli,
        "_client_factory",
        lambda cfg, db: EntrezClient(
            cfg,
            db,
            transport=_mock_transport(fail_biosample=True),
            max_retries=0,
            sleep_fn=lambda _s: None,
            use_cache=False,
        ),
    )
    partial = runner.invoke(cli.app, ["brief", "PRJNA123456", "--format", "json"])
    assert partial.exit_code == 5
    data = json.loads(partial.stdout)
    assert data["project"]["accession"] == "PRJNA123456"
    assert any("Failed to load BioSamples" in w for w in data["warnings"])
