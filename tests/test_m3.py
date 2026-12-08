"""Offline tests for M3: annotate (with quote validation), annotations, prior_verdicts, schema, guide."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from agent_sra import cli
from agent_sra.sources.entrez import EntrezClient
from tests.test_cli import _mock_transport

runner = CliRunner()


@pytest.fixture()
def m3_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache_file = tmp_path / "cache.db"
    monkeypatch.setenv("AGENT_SRA_CACHE", str(cache_file))
    monkeypatch.setattr(
        cli,
        "_client_factory",
        lambda cfg, db: EntrezClient(
            cfg, db, transport=_mock_transport(), max_retries=0, sleep_fn=lambda _s: None
        ),
    )
    return cache_file


def test_annotate_validates_quote_and_surfaces_prior_verdicts(m3_env: Path) -> None:
    # 1. Hallucinated quote MUST fail with exit code 1.
    bad = runner.invoke(
        cli.app,
        [
            "annotate",
            "PRJNA123456",
            "--verdict",
            "relevant",
            "--reason",
            "good",
            "--quote",
            "definitely not in metadata",
            "--format",
            "json",
        ],
    )
    assert bad.exit_code == 1
    assert json.loads(bad.stderr)["error"]["code"] == "usage_error"

    # 2. Quote from child BioSample attribute (with extra spaces / different case) MUST succeed.
    ok = runner.invoke(
        cli.app,
        [
            "annotate",
            "PRJNA123456",
            "--verdict",
            "relevant",
            "--reason",
            "APAP vs saline liver RNA-Seq",
            "--quote",
            "  apap   300 mg/kg ",
            "--query-id",
            "q_abc123",
            "--agent",
            "test-agent",
            "--format",
            "json",
        ],
    )
    assert ok.exit_code == 0
    ann = json.loads(ok.stdout)
    assert ann["accession"] == "PRJNA123456"
    assert ann["verdict"] == "relevant"

    # 3. Clearing HTTP cache MUST NOT delete saved annotations.
    cleared = runner.invoke(cli.app, ["cache", "clear", "--format", "json"])
    assert cleared.exit_code == 0

    # 4. `annotations` lists and exports TSV/JSON cleanly.
    listed = runner.invoke(cli.app, ["annotations", "--query-id", "q_abc123", "--format", "tsv"])
    assert listed.exit_code == 0
    lines = listed.stdout.splitlines()
    assert lines[0].startswith("id\taccession\tverdict\t")
    assert "PRJNA123456\trelevant\tproject" in lines[1]

    # 5. `brief` and `get` automatically display prior_verdicts.
    brief = runner.invoke(cli.app, ["brief", "PRJNA123456"])
    assert brief.exit_code == 0
    assert "## Prior verdicts" in brief.stdout
    assert "APAP vs saline liver RNA-Seq" in brief.stdout

    got = runner.invoke(cli.app, ["get", "PRJNA123456", "--format", "json"])
    assert got.exit_code == 0
    env = json.loads(got.stdout)
    assert env["results"][0]["prior_verdicts"][0]["verdict"] == "relevant"


def test_schema_and_guide_commands() -> None:
    for target in ("output", "entity", "annotation"):
        res = runner.invoke(cli.app, ["schema", target])
        assert res.exit_code == 0
        schema = json.loads(res.stdout)
        assert "properties" in schema

    bad_schema = runner.invoke(cli.app, ["schema", "unknown"])
    assert bad_schema.exit_code == 1

    guide = runner.invoke(cli.app, ["guide"])
    assert guide.exit_code == 0
    assert "agent-sra search projects" in guide.stdout
    assert "agent-sra brief" in guide.stdout
    assert "agent-sra annotate" in guide.stdout
