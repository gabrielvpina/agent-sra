"""Accession type detection and validation by INSDC prefix."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from agent_sra.sources.entrez import UsageError

EntityType = Literal["bioproject", "biosample", "study", "experiment", "sra_sample", "run"]

_PATTERNS: tuple[tuple[re.Pattern[str], EntityType, str], ...] = (
    (re.compile(r"^PRJ[NED][A-Z]\d+$"), "bioproject", "bioproject"),
    (re.compile(r"^SAM[NED][A-Z]?\d+$"), "biosample", "biosample"),
    (re.compile(r"^[SED]RP\d+$"), "study", "sra"),
    (re.compile(r"^[SED]RX\d+$"), "experiment", "sra"),
    (re.compile(r"^[SED]RS\d+$"), "sra_sample", "sra"),
    (re.compile(r"^[SED]RR\d+$"), "run", "sra"),
)
_GEO_PATTERN = re.compile(r"^GS[EM]\d+$")


@dataclass(frozen=True)
class ParsedAccession:
    accession: str
    entity_type: EntityType
    entrez_db: str


def parse_accession(raw: str) -> ParsedAccession:
    acc = raw.strip().upper()
    if _GEO_PATTERN.match(acc):
        raise UsageError(
            f"GEO accession '{acc}' is not supported yet (planned for M4).",
            "Pass the linked BioProject (PRJNA...), SRA Study (SRP...), or BioSample (SAMN...).",
        )
    for pattern, entity_type, entrez_db in _PATTERNS:
        if pattern.match(acc):
            return ParsedAccession(accession=acc, entity_type=entity_type, entrez_db=entrez_db)
    raise UsageError(
        f"Unrecognized accession format: '{raw}'.",
        "Expected PRJ[NED]..., SAM[NED]..., or [SED]R[PXSR]... (e.g., PRJNA123456, SAMN12345678).",
    )


def entrez_term(parsed: ParsedAccession) -> str:
    if parsed.entity_type == "bioproject":
        return f"{parsed.accession}[PRJA]"
    return f"{parsed.accession}[Accession]"
