# Antigravity Dream (`antigravity-dream`)

Native **Anthropic × Gemini** memory consolidation plugin for Google Antigravity.

## Highlights

1. **Zero-Token Background Bookkeeping (`Stop` Hook)**: Incrementally extracts compact, secret-redacted turn digests from `transcript.jsonl` into `<workspace>/.agents/dream/digests/` (auto-gitignored) in `<30ms` using Python 3.9+ standard library only.
2. **Zero-Token Threshold Notice (`SessionStart` Hook)**: When unconsolidated significant conversations reach **`>= 20` and `>= 7 days (168h)`** (or **`>= 40`** high-volume cap), displays an inline `metadata.user_markdown` reminder without sending any tokens to the model.
3. **Four-Tier Native Rule Routing**: Consolidates knowledge into `.agents/rules/dream-index.md` (`always_on`, ≤120 lines), `dream-glob-*.md` (`glob`), and `dream-topic-*.md` (`model_decision`)—leveraging Antigravity's native progressive disclosure and 20K rules budget while never touching handwritten `GEMINI.md` or `AGENTS.md`.
4. **Non-Destructive Staging + 6-Check Linter + Snapshot Rollback**: Stages candidates in `scratch/`, enforces frontmatter/budget/dead-path/relative-date/secret checks via `dream_lint.py`, presents a Proposal Artifact for approval, and backs up prior states to `.agents/dream/snapshots/` for one-command `--rollback`.

## Environment Tunables (Optional)

- `DREAM_MIN_CONVERSATIONS` (default: `20`)
- `DREAM_MIN_HOURS` (default: `168`)
- `DREAM_FORCE_CONVERSATIONS` (default: `40`)
- `DREAM_TRACK_GLOBAL` (default: `0`; set `1` to track non-workspace sessions in `~/.gemini/antigravity/scratch/.antigravity-dream-global`)
