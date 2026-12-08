"""Pydantic v2 data contracts for entities, output envelopes, and factor summaries."""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from agent_sra import SCHEMA_VERSION, __version__

EntityType = Literal["bioproject", "biosample", "study", "experiment", "sra_sample", "run"]
HintKind = Literal["match", "role", "caution"]
HintStrength = Literal["strong", "medium", "weak"]
Verdict = Literal["relevant", "partial", "irrelevant", "unclear"]
AnnotationScope = Literal["project", "sample", "run"]


class Annotation(BaseModel):
    id: int | None = None
    accession: str
    query_id: str | None = None
    verdict: Verdict
    scope: AnnotationScope = "project"
    reason: str
    quote: str
    agent: str | None = None
    created_at: str


class Provenance(BaseModel):
    source: str = "ncbi"
    fetched_at: str
    cache: bool


class Hint(BaseModel):
    kind: HintKind
    label: str
    field: str
    span: str | None = None
    method: str
    strength: HintStrength


class Attribute(BaseModel):
    key_raw: str
    key: str
    value_raw: str
    value: str


class Entity(BaseModel):
    type: EntityType
    accession: str
    links: dict[str, list[str]] = Field(default_factory=dict)
    structured: dict[str, Any] = Field(default_factory=dict)
    text: dict[str, Any] = Field(default_factory=dict)
    hints: list[Hint] = Field(default_factory=list)
    prior_verdicts: list[Annotation] = Field(default_factory=list)
    provenance: Provenance


class Meta(BaseModel):
    tool_version: str = __version__
    schema_version: str = SCHEMA_VERSION
    query: dict[str, Any]
    query_id: str
    fetched_at: str
    total: int
    returned: int
    offset: int = 0
    recall_caps: dict[str, int] | None = None
    recall_sources: dict[str, list[str]] | None = None
    explain: list[dict[str, Any]] | None = None


class Envelope(BaseModel):
    meta: Meta
    results: list[Entity]
    warnings: list[str] = Field(default_factory=list)


class FactorValue(BaseModel):
    value_raw: str
    value: str
    count: int


class FactorRow(BaseModel):
    factor: str
    values: list[FactorValue]


class SampleGroup(BaseModel):
    group_id: str
    count: int
    factors: dict[str, str]
    accessions: list[str]
    accession_range: str


class UnusualField(BaseModel):
    accession: str
    field: str
    text: str


class FactorAnalysis(BaseModel):
    total_samples: int
    factors: list[FactorRow] = Field(default_factory=list)
    constants: dict[str, str] = Field(default_factory=dict)
    identifier_keys: list[str] = Field(default_factory=list)
    groups: list[SampleGroup] = Field(default_factory=list)
    unusual_fields: list[UnusualField] = Field(default_factory=list)
    sample_titles_fallback: list[str] = Field(default_factory=list)


def make_query_id(query: dict[str, Any]) -> str:
    payload = json.dumps(query, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "q_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]
