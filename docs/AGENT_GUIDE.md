# agent-sra — Agent Usage Guide

`agent-sra` retrieves and summarizes NCBI BioProject, BioSample, and SRA metadata so you can inspect studies quickly without blowing up your context window.

## Recommended workflow

1. **Triage projects** (fast, lightweight list — does not expand all BioSamples):
   ```bash
   agent-sra search projects --species "Mus musculus" -k liver --any-term "acetaminophen,paracetamol,APAP" --strategy RNA-Seq --format brief
   ```
   - Use `--any-term "syn1,syn2,syn3"` for synonym groups (`OR`). Repeat `-k` or `--any-term` for `AND` blocks.
   - Use `--attr KEY=VALUE` for BioSample attributes (e.g., `--attr tissue=liver`).
   - Add `--explain` to see exact Entrez queries sent (never exposes `NCBI_API_KEY`).

2. **Inspect candidate projects** (factorizes BioSample attributes into constants, varying factors, and sample groups):
   ```bash
   agent-sra brief PRJNA1008557
   ```
   - Read raw descriptions and the factor matrix carefully; treat `Tool hints` as heuristics to verify against text.
   - Watch for `caution:` hints: `umbrella_project`, `no_sra_runs`, `mixed_strategies`, `mixed_layouts`, `mixed_platforms`.
   - If `## Truncated` appears, run the exact follow-up command listed there (or raise `--max-chars` / `--max-samples`).

3. **Export samples or runs** (or drill into one accession):
   ```bash
   agent-sra runs PRJNA1008557 --layout PAIRED --platform ILLUMINA --format ids > runs.txt
   agent-sra samples PRJNA1008557 --format json --fields accession,attributes
   agent-sra get SRX111 --format json
   ```

4. **Record curated verdicts** (optional — prevents duplicate work across sessions):
   ```bash
   agent-sra annotate PRJNA1008557 \
     --verdict relevant \
     --reason "Mouse liver APAP 500mg/kg vs saline, Illumina paired-end RNA-Seq, n=3" \
     --quote "500mg/kg Acetaminophen"
   agent-sra annotations --format tsv
   ```
   - `--quote` is verified against cached metadata (fails with exit code `1` if not found).
   - Recorded verdicts appear automatically as `prior_verdicts` in future `search` and `brief` calls.

## Output & exit-code contract

- `stdout` contains data only; errors go to `stderr` (as JSON when `--format json` or piped).
- Formats: `brief` (agent Markdown), `json` (envelope `{meta, results, warnings}`), `tsv`, `ids` (for `prefetch --option-file`), `table`.
- Schema inspection: `agent-sra schema output` or `agent-sra schema entity`.
- Exit codes:
  - `0` — OK (including `search` with 0 matches: returns `results: []` + suggestion in `warnings`)
  - `1` — Usage/validation error (bad accession, invalid date, unverified `--quote`)
  - `2` — Explicit accession not found (`get`/`brief`/`samples`/`experiments`/`runs`)
  - `3` — Network/API error after retries
  - `4` — NCBI rate limit (HTTP 429) exhausted — set `NCBI_API_KEY` (10 req/s vs 3 req/s)
  - `5` — Partial result (e.g., BioProject loaded, BioSamples failed; details in `warnings`)
