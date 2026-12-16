---
name: freshspec
description: Local-first, zero-dependency Stale-Doc & Contradiction Detector for PRDs, meeting notes, pricing sheets, proposals, and SOPs (.md, .txt, .docx, .pdf). Cuts context token usage by ~90-95% using local SQLite + FTS5 indexing before LLM adjudication.
---

# FreshSpec — Document Drift & Contradiction Detector

Keep PRDs, meeting notes, pricing sheets, proposals, and SOPs factually aligned with near-zero token burn.

## Hard Rules (Token Discipline)

1. **NEVER read the entire workspace manually.** Do not glob and open every document in the folder.
2. **Always run the local Python engine first** (`scripts/freshspec_engine.py`). It indexes incrementally in SQLite + FTS5, extracts hard facts (currency, dates, percentages, SLA metrics, scope changes), and returns at most 10 compact candidate pairs (< ~1,200 tokens total).
3. **Never auto-edit files without confirmation.** Present the Drift Report and proposed `SEARCH -> REPLACE` patches first, then execute `apply` only after the user approves (e.g., `/freshspec apply PAIR-01 PAIR-02` or "apply all").

---

## Workflow

### 1. Run Local Candidate Retrieval

Resolve the path to `scripts/freshspec_engine.py` relative to this skill directory and run it against the user's workspace (`--root <workspace_dir>`):

- **Full workspace scan (`/freshspec`):**
  ```bash
  python3 scripts/freshspec_engine.py --root . scan --format json
  ```
- **Single-file impact check (`/freshspec check <file>`):**
  ```bash
  python3 scripts/freshspec_engine.py --root . check <file> --format json
  ```
- **Index stats:**
  ```bash
  python3 scripts/freshspec_engine.py --root . stats --format text
  ```

> On Windows environments where `python3` is not aliased, use `python`.

If `candidate_pairs` is empty, report that the workspace is aligned (0 unverified drift candidates) and stop.

### 2. Adjudicate Returned Pairs

For each pair in `candidate_pairs`, compare `source` (higher authority or newer decision) against `target` (older/stale document) and classify it as exactly one of:

- **`CONTRADICTION`**: Direct factual conflict (e.g., `$850` vs `$500`, `Q2 2027` vs `Q1 2027`, `Pro tier only` vs `All tiers`, `14 days` vs `30 days`).
- **`OUTDATED_OMISSION`**: `source` introduces a deprecation, restriction, or policy change that `target` fails to reflect.
- **`NO_CONFLICT`**: False positive (different features, historical reference, or compatible statements).

### 3. Silence False Positives Immediately (`cache-verdict`)

For every pair classified as `NO_CONFLICT`, immediately cache the verdict in SQLite so future scans skip it at **0 token cost**:

```bash
python3 scripts/freshspec_engine.py --root . cache-verdict \
  --source-hash "<source.chunk_hash>" \
  --target-hash "<target.chunk_hash>" \
  --verdict NO_CONFLICT \
  --reason "<concise 1-line reason>"
```

### 4. Present the Drift Report

Output a crisp Drift Report table for all `CONTRADICTION` and `OUTDATED_OMISSION` findings:

| ID | Verdict | Newer Source of Truth | Stale Target | Conflict Summary |
| :--- | :--- | :--- | :--- | :--- |
| `PAIR-01` | `CONTRADICTION` | `file:L10-L15` | `file:L22-L28` | Short factual diff |

Below the table, include the exact proposed surgical patch (`SEARCH` -> `REPLACE`) for each actionable item, and ask:
> Reply with `/freshspec apply PAIR-01 ...` (or "apply all") to update the stale documents, or tell me which pairs to dismiss.

### 5. Surgical Patching (`/freshspec apply <ids>`)

Only after user approval, pass a JSON array of approved patches to `apply` via stdin or a temporary patch file:

```bash
python3 scripts/freshspec_engine.py --root . apply <<'EOF'
[
  {
    "file_path": "specs/prd-bulk-export.md",
    "search_block": "Target launch: Q1 2027",
    "replace_block": "Target launch: Q2 2027"
  }
]
EOF
```

- Always use `--dry-run` first if unsure about exact whitespace.
- After successful patching, re-run `scan --format json` (or `check <patched_file>`) only if the user asks to verify zero remaining drift.
