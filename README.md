# agent-sra

An **agent-first, domain-agnostic CLI** for searching, organizing, and inspecting public sequencing metadata on **NCBI** (**BioProject**, **BioSample**, and **SRA**).

Built primarily for **AI agents** (Claude Code, Codex, Antigravity, Gemini CLI, etc.), while staying fast and readable for researchers in the terminal.

![agent-sra workflow](docs/images/workflow.png)

---

## Why `agent-sra`?

Finding reusable public datasets on NCBI/SRA is slow and noisy — for both humans and LLMs:

- Metadata for a single study is split across **three databases** (study summary in *BioProject*, treatments/tissues/conditions in *BioSample*, library strategy/platform/runs in *SRA*).
- A project with 48 samples returns tens to hundreds of kilobytes of XML/JSON repeating the exact same attributes 48 times — wasting agent context windows.
- Real datasets hide subtle traps: *umbrella* projects with tens of thousands of runs, multi-species projects, mixed sequencing strategies, or sample tissues that contradict the project title.

**`agent-sra`** solves the metadata layer without trying to replace scientific judgment:

1. **High-recall, domain-agnostic search** combining organism/TaxID, synonym groups (`--any-term`), attributes, and technical SRA filters (`RNA-Seq`, `WGS`, `AMPLICON`, `ATAC-seq`, `ILLUMINA`, `OXFORD_NANOPORE`, `PAIRED`, …).
2. **Compact Markdown dossiers (`brief`)** that factorize repetitive BioSample attributes into **constants**, **varying experimental factors**, and **sample groups** — always preserving the submitter's original raw text.
3. **Verifiable heuristic hints** highlighting likely control groups and structural cautions (`umbrella_project`, `no_sra_runs`, mixed strategies/platforms/layouts).
4. **Curated verdict memory (`annotate`)** with automatic literal quote validation (`--quote`) to prevent hallucinated justifications and duplicate work across sessions.

> **Out of scope:** `agent-sra` does not download or align FASTQ files. Instead, it exports clean `SRR`/`ERR`/`DRR` ID lists or TSV tables ready to pipe into `prefetch` / `fasterq-dump`.

---

## Installation & setup

Requires **Python ≥ 3.11**.

```bash
git clone <repository-url>
cd agent-sra
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

For development (tests, linting, type checking):

```bash
pip install -e ".[dev]"
```

### Environment variables

NCBI recommends identifying requests with an email address and provides a free API key that raises the rate limit from **3 to 10 requests/second**:

```bash
export NCBI_EMAIL="you@example.org"
export NCBI_API_KEY="optional-ncbi-api-key"

# Optional overrides:
export AGENT_SRA_CACHE="$HOME/.cache/agent-sra/cache.db"
export AGENT_SRA_FORMAT="brief"   # default: table on TTY, json when piped
```

Verify your setup:

```bash
agent-sra config check
```

> **Secrets hygiene:** `NCBI_API_KEY` is never stored in SQLite cache keys, logs, error messages, or `--explain` traces.

---

## Step-by-step usage

The standard workflow has **4 steps**: search → read the `brief` → export samples or runs → (optionally) record verdicts.

### Step 1 — Search projects (`search projects`)

Project search performs **fast triage** (it does not expand every BioSample of every matched project) and works across any sequencing domain or method.

**Controlled transcriptomics (paired-end RNA-Seq):**
```bash
agent-sra search projects \
  --species "Mus musculus" \
  -k liver \
  --any-term "acetaminophen,paracetamol,APAP" \
  --strategy RNA-Seq \
  --layout PAIRED \
  --limit 5 \
  --format brief
```

**Environmental DNA / metabarcoding (fish 12S / MiFish eDNA):**
```bash
agent-sra search projects \
  --any-term "eDNA,environmental DNA" \
  --any-term "fish,teleost,12S,MiFish" \
  --strategy AMPLICON \
  --layout PAIRED \
  --limit 5 \
  --format brief
```

**Long-read shotgun metagenomics (Oxford Nanopore wastewater resistome):**
```bash
agent-sra search projects \
  --any-term "wastewater,sewage" \
  --any-term "antibiotic resistance,antimicrobial resistance,AMR,resistome" \
  --strategy WGS \
  --platform OXFORD_NANOPORE \
  --limit 5 \
  --format brief
```

**Plant epigenomics (ATAC-seq under thermal stress):**
```bash
agent-sra search projects \
  --species "Arabidopsis thaliana" \
  --any-term "heat,cold,temperature,thermal" \
  --strategy ATAC-seq \
  --limit 5 \
  --format brief
```

> **Tip:** Use `--any-term "syn1,syn2,syn3"` for synonym groups combined with `OR` (repeat the flag to combine multiple synonym groups with `AND`). Pass `--explain` to inspect the exact NCBI Entrez queries executed.

---

### Step 2 — Inspect a project (`brief`)

Once you spot promising candidates, run `agent-sra brief <PRJ>` to inspect the full experimental design in a few kilobytes:

```bash
agent-sra brief PRJNA1008557
```

Real output from NCBI:

```markdown
# PRJNA1008557 — Transcriptomic profiling of differentially expressed mRNA, lncRNA, miRNA and circRNA in liver tissue of acetaminophen induced liver injury mice [mRNA_APAP]
organism: Mus musculus (taxid 10090) · samples: 9 · experiments: 9 · runs: 9
strategy: RNA-Seq · platform: Illumina NovaSeq 6000 · layout: PAIRED · bases: 124.3 Gb · released: 2023-08-23
links: SRP456654 · PMID 42092122

## Project description (BioProject)
Acute liver failure is a serious clinical manifestation resulting from sudden liver injury...

## Experimental factors (from sample attributes)
| factor | values (n) |
|---|---|
| treatment | 500mg/kg Acetaminophen (3) · 500mg/kg Acetaminophen + 300μg/kg dmPGE2 (3) · Saline (3) |
constant: genotype=C57 BL6, tissue=Liver

## Sample groups
- G1 (3): treatment=500mg/kg Acetaminophen → SAMN37123838–SAMN37123840
- G2 (3): treatment=500mg/kg Acetaminophen + 300μg/kg dmPGE2 → SAMN37123835–SAMN37123837
- G3 (3): treatment=Saline → SAMN37123841–SAMN37123843

## Tool hints (heuristic, check against text)
- role: control (G3) — attributes.treatment "Saline"
- role: contrast_groups (2 non-control values) — attributes.treatment "500mg/kg Acetaminophen"

## Next commands
- agent-sra samples PRJNA1008557 --format json
- agent-sra runs PRJNA1008557 --format tsv
- agent-sra factors PRJNA1008557
```

On very large projects (such as umbrella consortia or genomic surveillance projects with thousands of runs), `brief` enforces an explicit character budget (`--max-chars 6000`) and sample/experiment cap (`--max-samples 500`), never cuts the header or factor matrix, and reports exact follow-up commands under `## Truncated`.

---

### Step 3 — Inspect samples, factors, and export runs

```bash
# Experimental factor matrix and sample groups only
agent-sra factors PRJNA1008557

# BioSamples in JSON with field projection (fewer tokens)
agent-sra samples PRJNA1008557 --format json --fields accession,attributes

# Export filtered runs as TSV
agent-sra runs PRJNA1008557 --layout PAIRED --platform ILLUMINA --format tsv > runs.tsv

# Export one accession per line for SRA Toolkit (prefetch)
agent-sra runs PRJNA1008557 --layout PAIRED --format ids > srr_list.txt
prefetch --option-file srr_list.txt

# Fetch any INSDC accession directly (PRJ*, SAM*, SRP*, SRX*, SRS*, SRR*)
agent-sra get SAMN37123841 --format json
```

---

### Step 4 — Record curation verdicts (`annotate` / `annotations`)

For multi-session curation or meta-analyses, agents or humans can store verified verdicts in the local SQLite database:

```bash
agent-sra annotate PRJNA1008557 \
  --verdict relevant \
  --reason "Mouse liver APAP 500mg/kg vs saline, Illumina paired-end RNA-Seq, n=3" \
  --quote "500mg/kg Acetaminophen"
```

- **Anti-hallucination check:** `--quote` is verified (whitespace-normalized, case-insensitive) against the project and its BioSample metadata. Unverified quotes fail with exit code `1`.
- **Cross-session memory:** previously annotated accessions automatically display `## Prior verdicts` in future `brief` and `search` outputs.
- **Export:** `agent-sra annotations --format tsv > curated.tsv` (running `agent-sra cache clear` clears only the HTTP cache and **never** deletes saved annotations).

---

## Using with AI agents

`agent-sra` follows a strict contract for autonomous agent execution:

- **Never prompts interactively.**
- **`stdout` = data only**; errors go to **`stderr`** (formatted as `{"error": {"code", "message", "hint"}}` when `--format json` or piped).
- **Built-in agent guide:** tell your agent in one line:
  > *"Use `agent-sra` to search NCBI sequencing datasets. Run `agent-sra guide` first."*
- **Versioned JSON Schema:** run `agent-sra schema output` (or `entity`, `annotation`).

### Exit codes

| Code | Meaning |
|---|---|
| `0` | Success (including `search` with 0 matches: returns `results: []` plus a hint in `warnings`) |
| `1` | Usage or validation error (malformed accession, invalid date, unverified `--quote`) |
| `2` | Explicit accession not found (`get`, `brief`, `samples`, `experiments`, `runs`) |
| `3` | Network or NCBI API error after retries |
| `4` | Rate limit exhausted (HTTP 429) — set `NCBI_API_KEY` |
| `5` | Partial result (e.g., BioProject loaded, BioSample fetch failed; details in `warnings`) |

---

## Quick reference

### Commands

| Command | Description |
|---|---|
| `agent-sra guide` | Print the concise agent usage guide (`docs/AGENT_GUIDE.md`) |
| `agent-sra search projects\|samples\|experiments\|runs` | Search at the chosen entity level with biological and technical filters |
| `agent-sra brief <ACC>` | Render a compact Markdown dossier (full project or single entity) |
| `agent-sra factors <PRJ>` | Show experimental factors, constants, and sample groups |
| `agent-sra get <ACC>...` | Fetch complete records for any INSDC accession |
| `agent-sra samples\|experiments\|runs <ACC>` | Traverse down the entity hierarchy |
| `agent-sra annotate <ACC>` | Record a verdict (`relevant\|partial\|irrelevant\|unclear`) with verified `--quote` |
| `agent-sra annotations` | List or export saved verdicts (`json`, `tsv`, `table`) |
| `agent-sra schema [output\|entity\|annotation]` | Print JSON Schema for outputs |
| `agent-sra config check` / `version` | Check environment configuration and versions |
| `agent-sra cache info\|clear` | Inspect or clear the SQLite HTTP cache (preserves annotations) |

### Output formats (`--format` / `-f`)

- `brief` — token-budgeted Markdown dossier (default for `agent-sra brief`)
- `json` — structured `{meta, results, warnings}` envelope (default when stdout is piped)
- `table` — readable terminal table (default on an interactive TTY)
- `tsv` — tab-separated flat columns for spreadsheets and shell pipelines
- `ids` — one accession per line (ready for `prefetch --option-file`)

---

## Caching & NCBI rate limits

All NCBI responses are cached in a single local SQLite database (`~/.cache/agent-sra/cache.db`) with TTLs (24h for searches/links, 7 days for records, 30 days for taxonomy). The same SQLite file coordinates rate limits **across concurrent processes** using `WAL` mode and `BEGIN IMMEDIATE`, preventing HTTP 429 errors even when an agent invokes multiple `agent-sra` commands in parallel.

---

## Development & testing

Tests are **100% offline** (no network access):

```bash
pytest
ruff check src tests
mypy
```

Architecture and design details are documented in [AGENTS.md](file:///Users/gvpina/sra-seek/AGENTS.md).

## License

MIT
