"""Safe XML and JSON parsers for NCBI BioProject, BioSample, and SRA payloads."""

from __future__ import annotations

import re
from typing import Any

from lxml import etree

from agent_sra.core.factors import canonicalize_key, normalize_text
from agent_sra.core.models import Attribute, Entity, Hint, Provenance

_HTML_BREAK_RE = re.compile(r"</p>\s*<p>|<br\s*/?>", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"</?(?:p|div|span|b|i|em|strong)\b[^>]*>", re.IGNORECASE)


def _clean_html_markup(text: str) -> str:
    if "<" not in text:
        return text
    cleaned = _HTML_BREAK_RE.sub("\n\n", text)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    return cleaned.strip()


def _safe_parser() -> etree.XMLParser:
    # Security boundary: never resolve external entities or hit network on NCBI XML.
    return etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False, recover=True)


def _xml_root(payload: bytes) -> etree._Element | None:
    if not payload or not payload.strip():
        return None
    return etree.fromstring(payload, parser=_safe_parser())


def _text(el: etree._Element | None) -> str:
    if el is None:
        return ""
    return "".join(el.itertext()).strip()


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def parse_bioproject_xml(xml_bytes: bytes, provenance: Provenance) -> list[Entity]:
    """Parse NCBI efetch db=bioproject XML into Entity records."""
    root = _xml_root(xml_bytes)
    if root is None:
        return []

    entities: list[Entity] = []
    docs = root.xpath(".//DocumentSummary")
    if not docs:
        docs = root.xpath(".//Project")

    for doc in docs:
        acc = (doc.xpath("string(.//ProjectID/ArchiveID/@accession)") or "").strip()
        if not acc:
            continue
        uid = (doc.xpath("string(.//ProjectID/ArchiveID/@id)") or "").strip()
        title = _clean_html_markup((doc.xpath("string(.//ProjectDescr/Title)") or "").strip())
        name = (doc.xpath("string(.//ProjectDescr/Name)") or "").strip()
        description = _clean_html_markup(
            (doc.xpath("string(.//ProjectDescr/Description)") or "").strip()
        )
        released = (doc.xpath("string(.//Submission/@submitted)") or "").strip()
        if not released:
            released = (doc.xpath("string(.//ProjectDescr/ProjectReleaseDate)") or "").strip()[:10]

        org_name = (doc.xpath("string(.//Organism/OrganismName)") or "").strip()
        taxid_raw = (doc.xpath("string(.//Organism/@taxID)") or "").strip()
        taxid = int(taxid_raw) if taxid_raw.isdigit() else None

        data_type = (doc.xpath("string(.//ProjectDataTypeSet/DataType)") or "").strip()
        is_umbrella = bool(doc.xpath(".//ProjectTypeTopAdmin"))

        pmids = _dedupe([str(p).strip() for p in doc.xpath(".//Publication/@id") if str(p).strip()])
        subprojects = _dedupe(
            [
                str(a).strip()
                for a in doc.xpath(".//ProjectLinks//MemberID/@accession")
                if str(a).strip() and str(a).strip() != acc
            ]
        )

        structured: dict[str, Any] = {
            "organism": {"name": org_name, "taxid": taxid} if (org_name or taxid) else None,
            "data_type": data_type or None,
            "released": released or None,
            "is_umbrella": is_umbrella,
        }
        if uid:
            structured["uid"] = uid
        links: dict[str, list[str]] = {}
        if pmids:
            links["pmid"] = pmids
        if subprojects:
            links["subprojects"] = subprojects

        hints: list[Hint] = []
        if is_umbrella:
            hints.append(
                Hint(
                    kind="caution",
                    label="umbrella_project",
                    field="structured.is_umbrella",
                    span=None,
                    method="structure",
                    strength="strong",
                )
            )

        entities.append(
            Entity(
                type="bioproject",
                accession=acc,
                links=links,
                structured=structured,
                text={"title": title, "name": name, "description": description},
                hints=hints,
                provenance=provenance,
            )
        )
    return entities


def parse_biosample_xml(xml_bytes: bytes, provenance: Provenance) -> list[Entity]:
    """Parse NCBI efetch db=biosample XML into Entity records preserving raw attributes."""
    root = _xml_root(xml_bytes)
    if root is None:
        return []

    entities: list[Entity] = []
    for sample in root.xpath(".//BioSample"):
        acc = (sample.get("accession") or "").strip()
        if not acc:
            continue
        title = (sample.xpath("string(./Description/Title)") or "").strip()
        sample_name = (sample.xpath("string(./Ids/Id[@db_label='Sample name'])") or "").strip()
        paragraphs = [_text(p) for p in sample.xpath("./Description/Comment/Paragraph") if _text(p)]
        description = "\n".join(paragraphs)

        org_el = sample.find("./Description/Organism")
        org_name = ""
        taxid: int | None = None
        if org_el is not None:
            org_name = (
                org_el.get("taxonomy_name") or (org_el.xpath("string(./OrganismName)") or "")
            ).strip()
            raw_tid = (org_el.get("taxonomy_id") or "").strip()
            taxid = int(raw_tid) if raw_tid.isdigit() else None

        package = (sample.xpath("string(./Package)") or "").strip()

        attributes: list[dict[str, str]] = []
        for attr in sample.xpath("./Attributes/Attribute"):
            key_raw = (
                attr.get("attribute_name")
                or attr.get("display_name")
                or attr.get("harmonized_name")
                or ""
            ).strip()
            value_raw = (attr.text or "").strip()
            if not key_raw:
                continue
            canonical_source = attr.get("harmonized_name") or key_raw
            a = Attribute(
                key_raw=key_raw,
                key=canonicalize_key(canonical_source),
                value_raw=value_raw,
                value=normalize_text(value_raw),
            )
            attributes.append(a.model_dump())

        links: dict[str, list[str]] = {}
        sra_ids = _dedupe([_text(el) for el in sample.xpath("./Ids/Id[@db='SRA']") if _text(el)])
        if sra_ids:
            links["sra_sample"] = sra_ids
        bp_links = _dedupe(
            [
                str(v).strip()
                for v in sample.xpath("./Links/Link[@target='bioproject']/@label")
                if str(v).strip()
            ]
        )
        if bp_links:
            links["bioproject"] = bp_links

        entities.append(
            Entity(
                type="biosample",
                accession=acc,
                links=links,
                structured={
                    "organism": {"name": org_name, "taxid": taxid} if (org_name or taxid) else None,
                    "package": package or None,
                    "sample_name": sample_name or None,
                    "attributes": attributes,
                },
                text={"title": title, "description": description},
                hints=[],
                provenance=provenance,
            )
        )
    return entities


def parse_sra_esummary(
    summaries: dict[str, dict[str, Any]], provenance: Provenance
) -> tuple[list[Entity], list[Entity]]:
    """Parse lightweight NCBI esummary db=sra JSON into Experiment and Run entities."""
    experiments: list[Entity] = []
    runs: list[Entity] = []
    seen_exp: set[str] = set()
    seen_run: set[str] = set()

    for _uid, doc in summaries.items():
        expxml_str = doc.get("expxml") or ""
        runs_str = doc.get("runs") or ""
        created = str(doc.get("createdate") or "").replace("/", "-")[:10] or None

        exp_root = _xml_root(f"<root>{expxml_str}</root>".encode()) if expxml_str else None
        runs_root = _xml_root(f"<root>{runs_str}</root>".encode()) if runs_str else None

        exp_acc = ""
        study_acc = ""
        bioproject_acc = ""
        biosample_acc = ""
        sra_sample_acc = ""
        exp_title = ""
        strategy = ""
        source = ""
        selection = ""
        layout = ""
        platform = ""
        instrument = ""
        org_name = ""
        taxid: int | None = None

        if exp_root is not None:
            exp_acc = (exp_root.xpath("string(.//Experiment/@acc)") or "").strip()
            exp_title = (exp_root.xpath("string(.//Summary/Title)") or "").strip()
            platform_el = exp_root.find(".//Summary/Platform")
            if platform_el is not None:
                platform = (_text(platform_el) or "").strip()
                instrument = (platform_el.get("instrument_model") or "").strip()
            strategy = (
                exp_root.xpath("string(.//Library_descriptor/LIBRARY_STRATEGY)") or ""
            ).strip()
            source = (exp_root.xpath("string(.//Library_descriptor/LIBRARY_SOURCE)") or "").strip()
            selection = (
                exp_root.xpath("string(.//Library_descriptor/LIBRARY_SELECTION)") or ""
            ).strip()
            if exp_root.xpath(".//Library_descriptor/LIBRARY_LAYOUT/PAIRED"):
                layout = "PAIRED"
            elif exp_root.xpath(".//Library_descriptor/LIBRARY_LAYOUT/SINGLE"):
                layout = "SINGLE"

            study_acc = (exp_root.xpath("string(.//Study/@acc)") or "").strip()
            bioproject_acc = (exp_root.xpath("string(.//Bioproject)") or "").strip()
            biosample_acc = (exp_root.xpath("string(.//Biosample)") or "").strip()
            sra_sample_acc = (exp_root.xpath("string(.//Sample/@acc)") or "").strip()
            org_el = exp_root.find(".//Organism")
            if org_el is not None:
                org_name = (org_el.get("ScientificName") or "").strip()
                raw_tid = (org_el.get("taxid") or "").strip()
                taxid = int(raw_tid) if raw_tid.isdigit() else None

        exp_run_accs: list[str] = []
        if runs_root is not None:
            for run_el in runs_root.xpath(".//Run"):
                run_acc = (run_el.get("acc") or "").strip()
                if not run_acc:
                    continue
                exp_run_accs.append(run_acc)
                if run_acc in seen_run:
                    continue
                seen_run.add(run_acc)
                total_spots = _safe_int(run_el.get("total_spots"))
                total_bases = _safe_int(run_el.get("total_bases"))
                run_links = _compact_links(
                    bioproject=bioproject_acc,
                    study=study_acc,
                    experiment=exp_acc,
                    biosample=biosample_acc,
                    sra_sample=sra_sample_acc,
                )
                runs.append(
                    Entity(
                        type="run",
                        accession=run_acc,
                        links=run_links,
                        structured={
                            "spots": total_spots,
                            "bases": total_bases,
                            "strategy": strategy or None,
                            "library_source": source or None,
                            "selection": selection or None,
                            "layout": layout or None,
                            "platform": platform or None,
                            "instrument": instrument or None,
                            "released": created,
                        },
                        text={},
                        hints=[],
                        provenance=provenance,
                    )
                )

        if exp_acc and exp_acc not in seen_exp:
            seen_exp.add(exp_acc)
            exp_links = _compact_links(
                bioproject=bioproject_acc,
                study=study_acc,
                biosample=biosample_acc,
                sra_sample=sra_sample_acc,
            )
            if exp_run_accs:
                exp_links["runs"] = _dedupe(exp_run_accs)
            experiments.append(
                Entity(
                    type="experiment",
                    accession=exp_acc,
                    links=exp_links,
                    structured={
                        "organism": {"name": org_name, "taxid": taxid}
                        if (org_name or taxid)
                        else None,
                        "strategy": strategy or None,
                        "library_source": source or None,
                        "selection": selection or None,
                        "layout": layout or None,
                        "platform": platform or None,
                        "instrument": instrument or None,
                        "released": created,
                    },
                    text={"title": exp_title},
                    hints=[],
                    provenance=provenance,
                )
            )

    experiments.sort(key=lambda e: e.accession)
    runs.sort(key=lambda e: e.accession)
    return experiments, runs


def parse_sra_xml(xml_bytes: bytes, provenance: Provenance) -> dict[str, list[Entity]]:
    """Parse full NCBI efetch db=sra EXPERIMENT_PACKAGE_SET XML."""
    root = _xml_root(xml_bytes)
    out: dict[str, list[Entity]] = {
        "studies": [],
        "experiments": [],
        "sra_samples": [],
        "runs": [],
    }
    if root is None:
        return out

    seen: dict[str, set[str]] = {k: set() for k in out}

    for pkg in root.xpath(".//EXPERIMENT_PACKAGE"):
        study_acc = (pkg.xpath("string(./STUDY/@accession)") or "").strip()
        exp_acc = (pkg.xpath("string(./EXPERIMENT/@accession)") or "").strip()
        sra_sample_acc = (pkg.xpath("string(./SAMPLE/@accession)") or "").strip()
        bp_acc = (
            pkg.xpath("string(./STUDY/IDENTIFIERS/EXTERNAL_ID[@namespace='BioProject'])") or ""
        ).strip()
        bs_acc = (
            pkg.xpath("string(./SAMPLE/IDENTIFIERS/EXTERNAL_ID[@namespace='BioSample'])") or ""
        ).strip()

        if study_acc and study_acc not in seen["studies"]:
            seen["studies"].add(study_acc)
            study_title = (pkg.xpath("string(./STUDY/DESCRIPTOR/STUDY_TITLE)") or "").strip()
            study_abstract = (pkg.xpath("string(./STUDY/DESCRIPTOR/STUDY_ABSTRACT)") or "").strip()
            pmids = _dedupe(
                [
                    _text(el)
                    for el in pkg.xpath("./STUDY/STUDY_LINKS//XREF_LINK[DB='pubmed']/ID")
                    if _text(el)
                ]
            )
            links = _compact_links(bioproject=bp_acc)
            if pmids:
                links["pmid"] = pmids
            out["studies"].append(
                Entity(
                    type="study",
                    accession=study_acc,
                    links=links,
                    structured={},
                    text={"title": study_title, "abstract": study_abstract},
                    hints=[],
                    provenance=provenance,
                )
            )

        strategy = (
            pkg.xpath("string(./EXPERIMENT/DESIGN/LIBRARY_DESCRIPTOR/LIBRARY_STRATEGY)") or ""
        ).strip()
        source = (
            pkg.xpath("string(./EXPERIMENT/DESIGN/LIBRARY_DESCRIPTOR/LIBRARY_SOURCE)") or ""
        ).strip()
        selection = (
            pkg.xpath("string(./EXPERIMENT/DESIGN/LIBRARY_DESCRIPTOR/LIBRARY_SELECTION)") or ""
        ).strip()
        layout = ""
        if pkg.xpath("./EXPERIMENT/DESIGN/LIBRARY_DESCRIPTOR/LIBRARY_LAYOUT/PAIRED"):
            layout = "PAIRED"
        elif pkg.xpath("./EXPERIMENT/DESIGN/LIBRARY_DESCRIPTOR/LIBRARY_LAYOUT/SINGLE"):
            layout = "SINGLE"

        platform = ""
        instrument = ""
        plat_children = pkg.xpath("./EXPERIMENT/PLATFORM/*")
        if plat_children:
            platform = str(plat_children[0].tag)
            instrument = (plat_children[0].xpath("string(./INSTRUMENT_MODEL)") or "").strip()

        run_accs: list[str] = []
        for run_el in pkg.xpath("./RUN_SET/RUN"):
            run_acc = (run_el.get("accession") or "").strip()
            if not run_acc:
                continue
            run_accs.append(run_acc)
            if run_acc not in seen["runs"]:
                seen["runs"].add(run_acc)
                out["runs"].append(
                    Entity(
                        type="run",
                        accession=run_acc,
                        links=_compact_links(
                            bioproject=bp_acc,
                            study=study_acc,
                            experiment=exp_acc,
                            biosample=bs_acc,
                            sra_sample=sra_sample_acc,
                        ),
                        structured={
                            "spots": _safe_int(run_el.get("total_spots")),
                            "bases": _safe_int(run_el.get("total_bases")),
                            "size_bytes": _safe_int(run_el.get("size")),
                            "strategy": strategy or None,
                            "library_source": source or None,
                            "selection": selection or None,
                            "layout": layout or None,
                            "platform": platform or None,
                            "instrument": instrument or None,
                            "released": (run_el.get("published") or "")[:10] or None,
                        },
                        text={},
                        hints=[],
                        provenance=provenance,
                    )
                )

        if exp_acc and exp_acc not in seen["experiments"]:
            seen["experiments"].add(exp_acc)
            exp_links = _compact_links(
                bioproject=bp_acc, study=study_acc, biosample=bs_acc, sra_sample=sra_sample_acc
            )
            if run_accs:
                exp_links["runs"] = _dedupe(run_accs)
            out["experiments"].append(
                Entity(
                    type="experiment",
                    accession=exp_acc,
                    links=exp_links,
                    structured={
                        "strategy": strategy or None,
                        "library_source": source or None,
                        "selection": selection or None,
                        "layout": layout or None,
                        "platform": platform or None,
                        "instrument": instrument or None,
                    },
                    text={
                        "title": (pkg.xpath("string(./EXPERIMENT/TITLE)") or "").strip(),
                        "design_description": (
                            pkg.xpath("string(./EXPERIMENT/DESIGN/DESIGN_DESCRIPTION)") or ""
                        ).strip(),
                    },
                    hints=[],
                    provenance=provenance,
                )
            )

        if sra_sample_acc and sra_sample_acc not in seen["sra_samples"]:
            seen["sra_samples"].add(sra_sample_acc)
            org_name = (pkg.xpath("string(./SAMPLE/SAMPLE_NAME/SCIENTIFIC_NAME)") or "").strip()
            raw_tid = (pkg.xpath("string(./SAMPLE/SAMPLE_NAME/TAXON_ID)") or "").strip()
            taxid = int(raw_tid) if raw_tid.isdigit() else None
            attrs: list[dict[str, str]] = []
            for sa in pkg.xpath("./SAMPLE/SAMPLE_ATTRIBUTES/SAMPLE_ATTRIBUTE"):
                k_raw = (sa.xpath("string(./TAG)") or "").strip()
                v_raw = (sa.xpath("string(./VALUE)") or "").strip()
                if k_raw:
                    attrs.append(
                        Attribute(
                            key_raw=k_raw,
                            key=canonicalize_key(k_raw),
                            value_raw=v_raw,
                            value=normalize_text(v_raw),
                        ).model_dump()
                    )
            out["sra_samples"].append(
                Entity(
                    type="sra_sample",
                    accession=sra_sample_acc,
                    links=_compact_links(bioproject=bp_acc, study=study_acc, biosample=bs_acc),
                    structured={
                        "organism": {"name": org_name, "taxid": taxid}
                        if (org_name or taxid)
                        else None,
                        "attributes": attrs,
                    },
                    text={"title": (pkg.xpath("string(./SAMPLE/TITLE)") or "").strip()},
                    hints=[],
                    provenance=provenance,
                )
            )

    for key in out:
        out[key].sort(key=lambda e: e.accession)
    return out


def _safe_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    s = raw.strip()
    return int(s) if s.isdigit() else None


def _compact_links(**pairs: str) -> dict[str, list[str]]:
    return {k: [v] for k, v in pairs.items() if v}
