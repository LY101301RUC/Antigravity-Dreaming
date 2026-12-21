# Dream Consolidation & Routing Rubric

Apply these rules strictly during **Step 2 (Holistic Consolidate & Four-Tier Route)**.

---

## 1. Truth Hierarchy (Conflict Resolution)

When historical session digests and existing `dream-*.md` rules conflict, resolve in strict priority order:

1. **Live Disk Reality (`workspace_tree_snapshot`)**: Highest authority. If an older note references `scripts/old_clean.py` and the current tree only has `src/clean_panel.py` (or the file was deleted), update to the live path or drop the stale entry. Never emit a path that does not exist on disk.
2. **Latest Explicit User Corrections / Decisions**: Newer user instructions (`timestamp` order) supersede earlier decisions (e.g., switching an empirical specification from stock to installation flow, or migrating test runners).
3. **Verified Execution Outcomes**: Commands/approaches that succeeded after fixing an error supersede the failed attempts. Keep only the root cause and working command; discard intermediate debugging noise.
4. **Existing `dream-*.md` Rules**: Retain stable, uncontradicted facts; merge new related items rather than appending duplicate bullets.
5. **Tentative / Abandoned Explorations**: Prune dead-end hypotheses that were rejected or superseded.

---

## 2. Anti-Duplication Against Handwritten Rules

Inspect `handwritten_rules_readonly_do_not_duplicate` in `dream_bundle.json` (which contains read-only excerpts of the user's `GEMINI.md` and `AGENTS.md`).
- **Do not repeat** preferences, global style rules, or project constraints that the user already wrote manually.
- **Never generate** `GEMINI.md` or `AGENTS.md`; all outputs must stay strictly inside `dream-*.md`.

---

## 3. Four-Tier Antigravity Routing

Route consolidated knowledge by scope so Antigravity loads only what is needed on each turn:

| Target File Pattern | Required YAML Frontmatter | Budget Cap | What Belongs Here |
| :--- | :--- | :--- | :--- |
| `dream-index.md` | `trigger: always_on`<br>`description: "..."` | **≤ 120 lines**<br>**≤ 6,000 bytes** | Active project baseline/entrypoints, cross-cutting non-obvious invariants, recent key architectural/research decisions (with `YYYY-MM-DD`), and a brief directory of existing `dream-glob-*` / `dream-topic-*` files. |
| `dream-glob-<slug>.md` | `trigger: glob`<br>`globs: "*.do, *.dta"`<br>`description: "..."` | **≤ 12,000 bytes** | File-type or folder-specific pitfalls and conventions (e.g. Stata `.do` rules, LaTeX/Word rendering checks, Python/TS module rules). Costs **0 tokens** until matching files are touched. |
| `dream-topic-<slug>.md` | `trigger: model_decision`<br>`description: "..."` *(≥10 chars, specific trigger phrasing)* | **≤ 12,000 bytes** | Deep domain context, dataset/variable definitions, non-trivial bug postmortems, or subsystem architecture. Only `description` is inlined until relevant. |
| *(Proposal Note Only)* | *Do not write file automatically* | N/A | When an identical 3+ step procedural workflow appears across ≥ 2 sessions, propose promoting it to `.agents/skills/<name>/SKILL.md` in the Proposal Artifact. |

*(Aggregate size across all `dream-*.md` files must stay ≤ 24,000 bytes.)*

---

## 4. Mandatory Hygiene Standards

1. **Absolute Dates Only**: Convert every relative time reference (`昨天`, `前天`, `上周`, `上个月`, `前几天`, `刚才`, `yesterday`, `last week`, `a few days ago`, etc.) into an explicit `YYYY-MM-DD` date computed from that turn's ISO `timestamp` (or `reference_date_utc`). `dream_lint.py` will reject any remaining relative time terms.
2. **Dense, Verifiable Bullets**: State concrete facts, commands, variable names, and exact paths in backticks. Omit conversational narrative ("In session 3 the user asked...").
3. **Zero Credentials**: Never include API keys, tokens, passwords, or private URLs with embedded secrets.
