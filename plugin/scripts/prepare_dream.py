#!/usr/bin/env python3
"""Prepare a quota-bounded Dream consolidation input bundle for Gemini.

Hard quota safeguards:
- MAX_SESSIONS_PER_DREAM = 30 (batches large backlogs cleanly; target_cursors only tracks included batch)
- MAX_TURNS_PER_SESSION = 10 (prioritizes turns with file edits, command errors, and conclusions)
- MAX_BUNDLE_BYTES = 40,000 (strictly under read_file's 46,080-byte single-read limit -> zero pagination loops)
- Per-line JSON fault isolation & symlink escape blocking
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dream_core import (  # noqa: E402
    ensure_dream_dirs,
    evaluate_dream_gate,
    format_iso_utc,
    get_dream_paths,
    list_pending_conversations,
    load_ledger,
    redact_secrets,
    resolve_workspace_root,
    utc_now,
)

IGNORED_DIRS = {
    ".git",
    ".hg",
    ".svn",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    ".next",
    ".nuxt",
    "target",
}

MAX_SESSIONS_PER_DREAM = 30
MAX_TURNS_PER_SESSION = 10
MAX_BUNDLE_BYTES = 44000  # Strictly < 46,080 bytes (Antigravity read_file byte cap)
MAX_BUNDLE_LINES = 740    # Strictly < 800 lines (Antigravity read_file line cap)
MAX_TREE_FILES = 250
MAX_HANDWRITTEN_EXCERPT_CHARS = 1800


def collect_workspace_tree(workspace_root: Path, max_files: int = MAX_TREE_FILES) -> Dict[str, Any]:
    top_level_entries: List[str] = []
    try:
        for item in sorted(workspace_root.iterdir(), key=lambda p: p.name):
            if item.name in IGNORED_DIRS or item.is_symlink():
                continue
            suffix = "/" if item.is_dir() else ""
            top_level_entries.append(item.name + suffix)
    except OSError:
        pass

    files: List[str] = []
    truncated = False
    for root, dirs, filenames in os.walk(str(workspace_root), followlinks=False):
        rel_root = Path(root).relative_to(workspace_root)
        dirs[:] = sorted(
            d
            for d in dirs
            if d not in IGNORED_DIRS
            and not (Path(root) / d).is_symlink()
            and not (rel_root == Path(".agents") and d == "dream")
        )
        for fname in sorted(filenames):
            if fname == ".DS_Store" or fname.endswith((".pyc", ".pyo")):
                continue
            fpath = Path(root) / fname
            if fpath.is_symlink():
                continue
            rel_path = fname if str(rel_root) == "." else str(rel_root / fname)
            files.append(rel_path)
            if len(files) >= max_files:
                truncated = True
                break
        if truncated:
            break

    return {
        "top_level": top_level_entries,
        "files": files,
        "truncated": truncated,
    }


def load_existing_dream_rules(rules_dir: Path) -> Dict[str, str]:
    existing: Dict[str, str] = {}
    if not rules_dir.exists() or rules_dir.is_symlink():
        return existing
    resolved_rules_dir = rules_dir.resolve()
    for md_file in sorted(rules_dir.glob("dream-*.md")):
        if md_file.is_symlink() or not md_file.is_file():
            continue
        try:
            if md_file.resolve().parent != resolved_rules_dir:
                continue
            existing[md_file.name] = md_file.read_text(encoding="utf-8")
        except OSError:
            continue
    return existing


def load_handwritten_rules_readonly(workspace_root: Path, max_chars: int = MAX_HANDWRITTEN_EXCERPT_CHARS) -> Dict[str, str]:
    candidates = [
        ("workspace/GEMINI.md", workspace_root / "GEMINI.md"),
        ("workspace/AGENTS.md", workspace_root / "AGENTS.md"),
        ("workspace/.agents/GEMINI.md", workspace_root / ".agents" / "GEMINI.md"),
        ("workspace/.agents/AGENTS.md", workspace_root / ".agents" / "AGENTS.md"),
        ("global/~/.gemini/GEMINI.md", Path.home() / ".gemini" / "GEMINI.md"),
        ("global/~/.gemini/AGENTS.md", Path.home() / ".gemini" / "AGENTS.md"),
    ]
    out: Dict[str, str] = {}
    for label, path in candidates:
        if path.exists() and not path.is_symlink() and path.is_file():
            try:
                txt = redact_secrets(path.read_text(encoding="utf-8").strip())
                if txt:
                    if len(txt) > max_chars:
                        txt = txt[:max_chars] + "\n...[truncated]"
                    out[label] = txt
            except OSError:
                continue
    return out


def _select_high_signal_turns(turns: List[Dict[str, Any]], max_turns: int = MAX_TURNS_PER_SESSION) -> List[Dict[str, Any]]:
    if len(turns) <= max_turns:
        return turns
    # Always preserve first turn and last 2 turns; rank middle turns by edits/errors
    scored = []
    for idx, t in enumerate(turns[1:-2], start=1):
        score = 0
        if t.get("files_modified"):
            score += 4
        if any("error" in c for c in (t.get("commands") or [])):
            score += 3
        if t.get("user_request"):
            score += 1
        scored.append((score, idx, t))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    keep_middle = sorted(scored[: max(0, max_turns - 3)], key=lambda item: item[1])
    return [turns[0]] + [item[2] for item in keep_middle] + turns[-2:]


def _compact_turn_text(turn: Dict[str, Any], max_str: int) -> Dict[str, Any]:
    out = dict(turn)
    for field in ("user_request", "assistant_conclusion"):
        val = out.get(field)
        if isinstance(val, str) and len(val) > max_str:
            out[field] = val[:max_str] + "...[trimmed]"
    return out


def collect_unconsolidated_sessions(
    workspace_root: Path,
    ledger: Dict[str, Any],
    max_sessions: int = MAX_SESSIONS_PER_DREAM,
) -> tuple[List[Dict[str, Any]], Dict[str, int], int]:
    paths = get_dream_paths(workspace_root)
    all_pending_ids = list_pending_conversations(ledger)
    selected_ids = all_pending_ids[:max_sessions]
    remaining_backlog = max(0, len(all_pending_ids) - len(selected_ids))
    convs = ledger.get("conversations", {})

    sessions_out: List[Dict[str, Any]] = []
    target_cursors: Dict[str, int] = {}

    for cid in selected_ids:
        meta = convs.get(cid, {})
        last_step = int(meta.get("last_extracted_step", -1))
        cons_step = int(meta.get("consolidated_step", -1))
        target_cursors[cid] = last_step

        digest_file = paths["digests_dir"] / f"{cid}.jsonl"
        turns: List[Dict[str, Any]] = []
        if digest_file.exists() and not digest_file.is_symlink():
            try:
                raw_lines = digest_file.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                raw_lines = []
            # Per-line fault isolation: one corrupt JSON line never drops subsequent lines
            for line in raw_lines:
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                step_range = rec.get("step_range") or [-1, -1]
                end_step = int(step_range[1]) if len(step_range) > 1 else -1
                if end_step > cons_step:
                    turns.append(rec)

        sessions_out.append(
            {
                "conversation_id": cid,
                "first_seen_at": meta.get("first_seen_at"),
                "updated_at": meta.get("updated_at"),
                "files_touched": (meta.get("files_touched") or [])[:25],
                "turns": _select_high_signal_turns(turns, MAX_TURNS_PER_SESSION),
            }
        )

    return sessions_out, target_cursors, remaining_backlog


def _serialize_compact_readable(bundle: Dict[str, Any]) -> str:
    """Serialize bundle with 1 line per turn & compact file arrays so line count stays < 740 lines."""
    lines: List[str] = ["{"]
    top_keys = [
        "schema_version",
        "marker",
        "run_id",
        "prepared_at_utc",
        "reference_date_utc",
        "workspace_root",
        "staging_dir",
        "candidates_dir",
        "remaining_backlog_sessions",
        "gate",
        "target_cursors",
        "existing_dream_rules",
        "handwritten_rules_readonly_do_not_duplicate",
        "workspace_tree_snapshot",
    ]
    for key in top_keys:
        if key in bundle:
            val_json = json.dumps(bundle[key], ensure_ascii=False)
            lines.append(f"  {json.dumps(key)}: {val_json},")

    sessions = bundle.get("unconsolidated_sessions", [])
    if not sessions:
        lines.append('  "unconsolidated_sessions": []')
    else:
        lines.append('  "unconsolidated_sessions": [')
        for s_idx, sess in enumerate(sessions):
            s_comma = "," if s_idx < len(sessions) - 1 else ""
            header = {
                "conversation_id": sess.get("conversation_id"),
                "first_seen_at": sess.get("first_seen_at"),
                "updated_at": sess.get("updated_at"),
                "files_touched": sess.get("files_touched", []),
            }
            turns = sess.get("turns", [])
            if not turns:
                lines.append(f"    {json.dumps({**header, 'turns': []}, ensure_ascii=False)}{s_comma}")
            else:
                prefix = json.dumps(header, ensure_ascii=False)[:-1]
                lines.append(f'    {prefix}, "turns": [')
                for t_idx, turn in enumerate(turns):
                    t_comma = "," if t_idx < len(turns) - 1 else ""
                    lines.append(f"      {json.dumps(turn, ensure_ascii=False)}{t_comma}")
                lines.append(f"    ]}}{s_comma}")
        lines.append("  ]")

    lines.append("}")
    return "\n".join(lines) + "\n"


def _fits_single_read(serialized: str, max_bytes: int, max_lines: int) -> bool:
    return len(serialized.encode("utf-8")) <= max_bytes and len(serialized.splitlines()) <= max_lines


def _enforce_bundle_byte_budget(
    bundle: Dict[str, Any],
    max_bytes: int = MAX_BUNDLE_BYTES,
    max_lines: int = MAX_BUNDLE_LINES,
) -> str:
    """Progressively trim bundle payloads so output fits 1 single read_file call (<=44KB and <=740 lines)."""
    serialized = _serialize_compact_readable(bundle)
    if _fits_single_read(serialized, max_bytes, max_lines):
        return serialized

    # Stage 1: trim workspace tree listing and handwritten rule excerpts
    tree = bundle.get("workspace_tree_snapshot", {})
    if isinstance(tree, dict) and len(tree.get("files", [])) > 80:
        tree["files"] = tree["files"][:80]
        tree["truncated"] = True
    hw = bundle.get("handwritten_rules_readonly_do_not_duplicate", {})
    if isinstance(hw, dict):
        for k in list(hw.keys()):
            if len(hw[k]) > 600:
                hw[k] = hw[k][:600] + "\n...[trimmed]"

    serialized = _serialize_compact_readable(bundle)
    if _fits_single_read(serialized, max_bytes, max_lines):
        return serialized

    # Stage 2: tighten per-turn text strings and cap turns per session to 4
    for sess in bundle.get("unconsolidated_sessions", []):
        sess["turns"] = [_compact_turn_text(t, 200) for t in _select_high_signal_turns(sess.get("turns", []), 4)]

    serialized = _serialize_compact_readable(bundle)
    if _fits_single_read(serialized, max_bytes, max_lines):
        return serialized

    # Stage 3: reduce batch size from the tail, popping target_cursors in lockstep so deferred sessions stay pending!
    sessions = bundle.get("unconsolidated_sessions", [])
    cursors = bundle.get("target_cursors", {})
    while len(sessions) > 1 and not _fits_single_read(serialized, max_bytes, max_lines):
        dropped = sessions.pop()
        dropped_cid = dropped.get("conversation_id")
        if dropped_cid in cursors:
            del cursors[dropped_cid]
        bundle["remaining_backlog_sessions"] = int(bundle.get("remaining_backlog_sessions", 0)) + 1
        serialized = _serialize_compact_readable(bundle)

    return serialized


def inspect_status(workspace_root: Path) -> Dict[str, Any]:
    paths = get_dream_paths(workspace_root)
    ledger = load_ledger(workspace_root)
    gate = evaluate_dream_gate(ledger)
    existing_rules = load_existing_dream_rules(paths["rules_dir"])
    snapshots: List[str] = []
    if paths["snapshots_dir"].exists():
        snapshots = sorted(p.name for p in paths["snapshots_dir"].iterdir() if p.is_dir())

    return {
        "ok": True,
        "workspace_root": str(workspace_root),
        "last_dream_at": ledger.get("last_dream_at"),
        "last_dream_run_id": ledger.get("last_dream_run_id"),
        "last_notified_at": ledger.get("last_notified_at"),
        "total_tracked_conversations": len(ledger.get("conversations", {})),
        "gate": gate,
        "active_dream_rules": {
            name: {
                "lines": len(content.splitlines()),
                "bytes": len(content.encode("utf-8")),
            }
            for name, content in existing_rules.items()
        },
        "available_snapshots": snapshots[-10:],
    }


def build_dream_bundle(
    workspace_root: Path,
    staging_base_dir: Path,
    force: bool = False,
) -> Dict[str, Any]:
    paths = ensure_dream_dirs(workspace_root)
    ledger = load_ledger(workspace_root)
    gate = evaluate_dream_gate(ledger)
    sessions, target_cursors, remaining_backlog = collect_unconsolidated_sessions(workspace_root, ledger)
    existing_rules = load_existing_dream_rules(paths["rules_dir"])

    if not sessions and not force:
        return {
            "ok": True,
            "action_needed": False,
            "reason": "no_unconsolidated_significant_sessions",
            "workspace_root": str(workspace_root),
            "gate": gate,
            "existing_dream_rule_names": sorted(existing_rules.keys()),
        }

    now = utc_now()
    run_id = now.strftime("%Y%m%dT%H%M%SZ")
    run_dir = staging_base_dir / run_id
    suffix = 1
    while run_dir.exists():
        run_dir = staging_base_dir / f"{run_id}_{suffix}"
        suffix += 1
    candidates_dir = run_dir / "candidates"
    candidates_dir.mkdir(parents=True, exist_ok=True)

    bundle: Dict[str, Any] = {
        "schema_version": 1,
        "marker": "[antigravity-dream-run]",
        "run_id": run_dir.name,
        "prepared_at_utc": format_iso_utc(now),
        "reference_date_utc": now.strftime("%Y-%m-%d"),
        "workspace_root": str(workspace_root),
        "staging_dir": str(run_dir),
        "candidates_dir": str(candidates_dir),
        "gate": gate,
        "remaining_backlog_sessions": remaining_backlog,
        "target_cursors": target_cursors,
        "existing_dream_rules": existing_rules,
        "handwritten_rules_readonly_do_not_duplicate": load_handwritten_rules_readonly(workspace_root),
        "workspace_tree_snapshot": collect_workspace_tree(workspace_root),
        "unconsolidated_sessions": sessions,
    }

    serialized_bundle = _enforce_bundle_byte_budget(bundle, max_bytes=MAX_BUNDLE_BYTES)
    bundle_path = run_dir / "dream_bundle.json"
    bundle_path.write_text(serialized_bundle, encoding="utf-8")

    return {
        "ok": True,
        "action_needed": True,
        "run_id": run_dir.name,
        "workspace_root": str(workspace_root),
        "staging_dir": str(run_dir),
        "candidates_dir": str(candidates_dir),
        "bundle_path": str(bundle_path),
        "bundle_bytes": len(serialized_bundle.encode("utf-8")),
        "unconsolidated_session_count": len(bundle["unconsolidated_sessions"]),
        "remaining_backlog_sessions": bundle["remaining_backlog_sessions"],
        "existing_dream_rule_names": sorted(existing_rules.keys()),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Prepare or inspect Antigravity Dream state.")
    parser.add_argument("--workspace", default=None, help="Explicit workspace directory path")
    parser.add_argument(
        "--staging-base",
        default=None,
        help="Base scratch directory for dream staging (defaults to ./dream-staging)",
    )
    parser.add_argument("--status-only", action="store_true", help="Inspect current ledger and rule status only")
    parser.add_argument("--force", action="store_true", help="Prepare bundle even when 0 new sessions are pending")
    parser.add_argument("--global-fallback", action="store_true", help="Use global scratch fallback if no workspace")
    args = parser.parse_args()

    ws = resolve_workspace_root(
        explicit_workspace=args.workspace,
        cwd=os.getcwd(),
        allow_global_fallback=args.global_fallback,
    )
    if ws is None:
        sys.stdout.write(
            json.dumps(
                {
                    "ok": False,
                    "error": "No active project workspace detected. Pass --workspace /path/to/project (or --global-fallback).",
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )
        return 1

    if args.status_only:
        res = inspect_status(ws)
        sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0

    staging_base = Path(args.staging_base).expanduser().resolve() if args.staging_base else (Path.cwd() / "dream-staging")
    res = build_dream_bundle(ws, staging_base, force=args.force)
    sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
