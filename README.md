# FreshSpec

**Keep your PRDs, meeting notes, pricing sheets, and SOPs aligned—with near-zero token burn.**

FreshSpec is a local-first, **zero-dependency** Claude/AI agent plugin and CLI skill that detects **factual and semantic contradictions across business and product documents** (`.md`, `.txt`, `.docx`, and text-based `.pdf`).

Unlike code-sync linters that compare `git diff` against `README.md`, FreshSpec catches real-world document drift—like a Tuesday meeting note delaying a launch from `Q1 2027` to `Q2 2027` while the PRD still promises `Q1 2027`, or a `FINAL` pricing sheet raising onboarding fees from `$500` to `$850` while your sales proposal template still quotes `$500`.

---

## 10-Second Demo

Run FreshSpec directly on the included [`examples/sample-workspace/`](examples/sample-workspace/):

```bash
python3 skills/freshspec/scripts/freshspec_engine.py \
  --root examples/sample-workspace \
  scan --format text
```

```text
FreshSpec Scan — 4 files (4 updated, 0 cached)
Candidate Drift Pairs: 7

[PAIR-02] (score=18.0) Fact collision (DATE): 'Q2 2027' vs 'Q1 2027' on shared topic [bulk, launch]
          | Change trigger (delayed, no longer, pro only) matched via FTS5
  SOURCE (rank 3, 2026-12-16): notes/2026-12-16-weekly-sync.md:10-14 (Bulk Export Launch Timeline & Packaging)
  TARGET (rank 2, 2026-10-12): specs/prd-bulk-export.md:13-17 (Bulk Export PRD > Launch Timeline & Packaging)

[PAIR-03] (score=18.0) Fact collision (CURRENCY): '$850' vs '$500' on shared topic [fee, onboarding, one-time, standard]
          | Change trigger (increased) matched via FTS5
  SOURCE (rank 1, 2026-12-10): pricing/pricing-2027-FINAL.md:15-18 (Onboarding & Implementation Fees)
  TARGET (rank 2, 2026-09-20): templates/client-proposal-v3.md:13-16 (Onboarding & Implementation Fees)

[PAIR-04] (score=16.5) Fact collision (SLA_METRIC): '14 days' vs '30 days' on shared topic [initial, refund, window]
          | Change trigger (no longer, reduced) matched via FTS5
  SOURCE (rank 1, 2026-12-10): pricing/pricing-2027-FINAL.md:19-21 (Billing & Refund Policy)
  TARGET (rank 2, 2026-09-20): templates/client-proposal-v3.md:17-19 (Billing Terms & Guarantees)
```

In Claude Code (or any agent with the FreshSpec skill):

```text
You: /freshspec
```

Claude runs the local SQLite + FTS5 funnel (reading **0 full files**), adjudicates only the compact candidate pairs, silences false positives in SQLite, and presents a ready-to-apply Drift Report:

| ID | Verdict | Newer Source of Truth | Stale Target | Conflict Summary |
| :--- | :--- | :--- | :--- | :--- |
| `PAIR-02` | `CONTRADICTION` | `notes/2026-12-16-weekly-sync.md:10-14` | `specs/prd-bulk-export.md:13-17` | Launch delayed `Q1 2027` -> `Q2 2027`; restricted to `Pro only` |
| `PAIR-03` | `CONTRADICTION` | `pricing/pricing-2027-FINAL.md:15-18` | `templates/client-proposal-v3.md:13-16` | Onboarding fee increased `$500` -> `$850` |
| `PAIR-04` | `CONTRADICTION` | `pricing/pricing-2027-FINAL.md:19-21` | `templates/client-proposal-v3.md:17-19` | Refund window reduced `30 days` -> `14 days` |

```text
You: /freshspec apply PAIR-02 PAIR-03 PAIR-04
```

FreshSpec executes exact `SEARCH -> REPLACE` surgical patches on `.md`, `.txt`, and `.docx` files without touching surrounding formatting.

---

## Why FreshSpec? (Token Savings Benchmark)

Traditional AI workflows dump every PRD, meeting note, and proposal into the context window on every check. FreshSpec moves indexing, chunking, fact extraction, and BM25 retrieval into a local SQLite database (`.freshspec/index.db`):

| Workspace Size | Naive Full-Folder LLM Scan | FreshSpec (First Scan) | FreshSpec (Cached / Unchanged Re-run) | Token Reduction |
| :--- | :---: | :---: | :---: | :---: |
| 10 business docs (~25 pages) | ~18,000 tokens | ~1,100 tokens | **0 tokens** | **~94%** |
| 50 business docs (~120 pages) | ~85,000 tokens | ~1,200 tokens | **0 tokens** | **~98.5%** |
| 200 business docs (~500 pages) | ~340,000+ tokens (overflow) | ~1,200 tokens | **0 tokens** | **~99.6%** |

---

## Architecture

```mermaid
flowchart LR
    A["Workspace Docs\n(.md, .txt, .docx, .pdf)"] --> B["Incremental SHA-256\nMulti-Format Parsers\n(Python Stdlib Only)"]
    B --> C["Local SQLite + FTS5\n(.freshspec/index.db)"]
    C --> D["Pass 1: Hard-Fact Collision\n($, Dates, %, SLA Metrics)"]
    C --> E["Pass 2: Change-Trigger\nBM25 FTS5 Retrieval"]
    D --> F["Authority & Recency\nResolution + Verdict Cache"]
    E --> F
    F --> G["Top <=10 Compact JSON Pairs\n(~1,200 tokens max)"]
    G --> H["LLM Adjudication\n(CONTRADICTION / NO_CONFLICT)"]
    H -->|NO_CONFLICT| C
    H -->|User Approved| I["Surgical Patching\n(.md, .txt, .docx)"]
```

### Zero Dependencies, Zero Background Calls
- **Python 3.9+ Standard Library only**: `sqlite3` (with `FTS5`), `re`, `hashlib`, `zipfile`, `xml.etree.ElementTree`, `zlib`, `pathlib`, `json`, `argparse`, `datetime`.
- **No `pip install` required**: No `python-docx`, `pypdf`, `langchain`, or vector DB servers.
- **Authority & Recency Resolution**: Automatically ranks `FINAL` / `APPROVED` / `SIGNED` documents above drafts, while allowing newer dated meeting notes containing explicit decision triggers (`delayed`, `postponed`, `deprecated`, `pro only`, `no longer`) to override older PRDs.

---

## Installation

### Claude Code / Plugin Marketplace
Add the FreshSpec marketplace directly inside Claude Code:

```text
/plugin marketplace add noah-tran/freshspec
/plugin install freshspec@freshspec
```

Or clone into your local plugins/skills directory:

```bash
git clone https://github.com/noah-tran/freshspec.git
```

### Available Slash Commands
- `/freshspec` — Scan the entire workspace for cross-document contradictions and stale facts.
- `/freshspec check <file>` — Check downstream drift impact immediately after editing a single file.
- `/freshspec apply <ids>` — Apply user-approved surgical `SEARCH -> REPLACE` patches.

---

## Standalone CLI Usage

```bash
# 1. Scan workspace (JSON output for agents or CI)
python3 skills/freshspec/scripts/freshspec_engine.py --root ./docs scan --format json

# 2. Check impact of one changed file
python3 skills/freshspec/scripts/freshspec_engine.py --root ./docs check pricing/pricing-2027-FINAL.md --format text

# 3. Cache a false-positive verdict (0 tokens on future runs)
python3 skills/freshspec/scripts/freshspec_engine.py --root ./docs cache-verdict \
  --source-hash <hash_a> --target-hash <hash_b> --verdict NO_CONFLICT --reason "Different tiers"

# 4. Dry-run and apply surgical patches
python3 skills/freshspec/scripts/freshspec_engine.py --root ./docs apply --patch patches.json --dry-run
python3 skills/freshspec/scripts/freshspec_engine.py --root ./docs apply --patch patches.json

# 5. Inspect local index stats
python3 skills/freshspec/scripts/freshspec_engine.py --root ./docs stats --format text
```

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

---

## License

MIT — see [LICENSE](LICENSE).
