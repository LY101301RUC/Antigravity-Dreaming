---
name: dream
description: >-
  Consolidate, deduplicate, and prune project memory across Antigravity sessions
  into native .agents/rules/dream-*.md rules (Anthropic × Gemini Dreaming workflow).
  Use when the user asks to run dream ("运行 dream", "/dream", "dream 整理记忆"),
  inspect dream memory status ("查看 dream 状态"), or roll back dream memory ("回滚 dream").
---

# Antigravity Dream — Memory Consolidation Skill

This skill executes the four-phase **Orient → Gather → Consolidate → Prune & Route** memory consolidation workflow tailored for Antigravity and Gemini 4 (`Gemini Helium` recommended for cost efficiency).

> **Safety Invariant**: Never edit `.agents/rules/dream-*.md`, `GEMINI.md`, or `AGENTS.md` directly with file-editing tools during consolidation. Always stage candidate files in `scratch/dream-staging/<run_id>/candidates/`, pass `dream_lint.py`, present a Proposal Artifact for user confirmation, and commit atomically via `commit_dream.py`.

Resolve `<SCRIPTS_DIR>` relative to this `SKILL.md` file: `../../scripts` (i.e. `<plugin_root>/scripts`).

---

## Mode A: Status Inspection ("查看 dream 状态")

When the user asks to check current memory/ledger status without running consolidation:

1. Run:
   ```bash
   python3 "<SCRIPTS_DIR>/prepare_dream.py" --status-only
   ```
   *(Pass `--workspace /abs/path/to/project` if the shell CWD is inside an ephemeral `scratch/` folder rather than the target project.)*
2. Report pending unconsolidated conversations, elapsed time since last dream, active `.agents/rules/dream-*.md` files (line/byte counts), and available rollback snapshots.

---

## Mode B: Snapshot Rollback ("回滚 dream")

When the user requests rolling back a previous Dream commit:

1. Run `prepare_dream.py --status-only` first to list `available_snapshots` and confirm with the user which snapshot (`latest` or specific `<snapshot_id>`) to restore.
2. After confirmation, run:
   ```bash
   python3 "<SCRIPTS_DIR>/commit_dream.py" --workspace "/abs/path/to/project" --rollback latest
   ```
3. Report restored and removed `dream-*.md` files.

---

## Mode C: Full Dream Consolidation ("运行 dream")

### Step 1: Orient & Gather Bundle (`[antigravity-dream-run]`)

1. Run `prepare_dream.py` using the current conversation's `<ArtifactDir>/scratch/dream-staging` as `--staging-base`:
   ```bash
   python3 "<SCRIPTS_DIR>/prepare_dream.py" --staging-base "<ArtifactDir>/scratch/dream-staging"
   ```
   *(Add `--force` only if the user explicitly requested a forced re-audit/cleanup when 0 new sessions are pending; add `--workspace /abs/path` if needed.)*
2. Check JSON output:
   - If `"action_needed": false`: tell the user there are no new unconsolidated significant sessions (and show current `existing_dream_rule_names`), then stop immediately without spending tokens.
   - If `"action_needed": true`: read the generated `bundle_path` (`dream_bundle.json`) and read [rubric.md](./references/rubric.md).

### Step 2: Holistic Consolidate & Four-Tier Route

Following [rubric.md](./references/rubric.md), synthesize `unconsolidated_sessions` + `existing_dream_rules` against `workspace_tree_snapshot` and `handwritten_rules_readonly_do_not_duplicate`.

Write the **complete desired set** of `dream-*.md` files into `candidates_dir` (`<staging_dir>/candidates/`):
- `dream-index.md` (`trigger: always_on`, ≤ 120 lines, ≤ 6,000 bytes) — required whenever any dream memory exists.
- `dream-glob-<slug>.md` (`trigger: glob`, with `globs` and `description`) — optional, for file-pattern-specific guardrails.
- `dream-topic-<slug>.md` (`trigger: model_decision`, with specific `description` ≥ 10 chars) — optional, for deep topic/domain knowledge.
- Omit any obsolete `dream-*.md` file from `candidates_dir` so `commit_dream.py` prunes it cleanly after snapshotting.

### Step 3: Deterministic Self-Verification (`dream_lint.py` — Max 3 Attempts)

Run the 6-check deterministic linter:
```bash
python3 "<SCRIPTS_DIR>/dream_lint.py" --staging-dir "<staging_dir>"
```
- **Hard Anti-Spinning Circuit Breaker**: You may run `dream_lint.py` **at most 3 times** per consolidation run.
- If `"ok": false` and `"circuit_breaker_tripped": false`: fix all listed `errors` inside `<candidates_dir>/` in one batch and re-run `dream_lint.py`.
- If `"circuit_breaker_tripped": true` (exit code `2`): **STOP IMMEDIATELY**. Do not call `dream_lint.py` or edit candidate files again; report the unresolved validation error plainly to the user and end your turn.
- Also note: `dream_bundle.json` is capped at ≤ 40 KB (≤ 30 sessions per batch). If `"remaining_backlog_sessions" > 0`, mention the remaining count in the Proposal Artifact, and **never** auto-start a second Dream batch in the same turn unless the user explicitly asks.

### Step 4: Present Proposal Artifact for User Review

1. Read [proposal_format.md](./references/proposal_format.md).
2. Create a user-facing Proposal Artifact at `<ArtifactDir>/dream_proposal_<run_id>.md` using `write_file` with:
   - `ArtifactMetadata`: `{"UserFacing": true, "RequestFeedback": true, "Summary": "Dream memory consolidation proposal (<added/modified/removed counts>)"}`
3. In your chat reply, point the user to the Proposal Artifact without duplicating its full contents, and wait for explicit confirmation before committing.

### Step 5: Atomic Commit & Snapshot

Once the user confirms the proposal:
1. Execute:
   ```bash
   python3 "<SCRIPTS_DIR>/commit_dream.py" --staging-dir "<staging_dir>"
   ```
2. Verify `"ok": true` and report the created `snapshot_id`, `written_files`, `removed_files`, and `conversations_advanced`.
