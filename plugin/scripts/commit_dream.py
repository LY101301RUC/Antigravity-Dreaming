#!/usr/bin/env python3
"""Atomic commit, garbage collection, and snapshot rollback engine for Antigravity Dream.

Safeguards:
- Re-verifies candidate rules with dream_lint before touching .agents/rules/
- Blocks symlinks inside .agents/rules/dream-*.md to prevent path traversal/escape
- Snapshots previous dream-*.md files and cursor state to .agents/dream/snapshots/<run_id>/
- Advances ledger cursors monotonically only up to target_cursors
- Prunes fully-consolidated digest files older than 30 days & caps ledger history at 500 entries
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dream_core import (  # noqa: E402
    FileLock,
    atomic_write_json,
    atomic_write_text,
    ensure_dream_dirs,
    format_iso_utc,
    load_ledger,
    parse_iso_utc,
    resolve_workspace_root,
    save_ledger,
    utc_now,
)
from dream_lint import FILENAME_RE, lint_candidates  # noqa: E402
from prepare_dream import load_existing_dream_rules  # noqa: E402

MAX_SNAPSHOTS_RETAINED = 10
DIGEST_RETENTION_DAYS = 30
MAX_LEDGER_CONVERSATIONS = 500


def _prune_old_snapshots(snapshots_dir: Path, keep: int = MAX_SNAPSHOTS_RETAINED) -> None:
    if not snapshots_dir.exists():
        return
    snaps = sorted([p for p in snapshots_dir.iterdir() if p.is_dir() and not p.is_symlink()], key=lambda p: p.name)
    if len(snaps) <= keep:
        return
    for old_dir in snaps[: len(snaps) - keep]:
        shutil.rmtree(old_dir, ignore_errors=True)


def _gc_consolidated_digests_and_ledger(
    digests_dir: Path,
    ledger: Dict[str, Any],
    now: datetime,
) -> int:
    """Delete digest files for fully consolidated conversations older than DIGEST_RETENTION_DAYS."""
    cutoff = now - timedelta(days=DIGEST_RETENTION_DAYS)
    convs = ledger.get("conversations", {})
    cleaned_digests = 0

    for cid, meta in list(convs.items()):
        if not isinstance(meta, dict):
            continue
        last_step = int(meta.get("last_extracted_step", -1))
        cons_step = int(meta.get("consolidated_step", -1))
        is_fully_consolidated = (cons_step >= last_step) or bool(meta.get("is_dream_run")) or bool(meta.get("is_subagent"))
        if not is_fully_consolidated:
            continue
        updated_dt = parse_iso_utc(meta.get("updated_at"))
        if updated_dt is not None and updated_dt < cutoff:
            dfile = digests_dir / f"{cid}.jsonl"
            if dfile.exists() and not dfile.is_symlink():
                try:
                    dfile.unlink()
                    cleaned_digests += 1
                except OSError:
                    pass

    # Cap total ledger conversation entries while never dropping unconsolidated ones
    if len(convs) > MAX_LEDGER_CONVERSATIONS:
        evictable = []
        for cid, meta in convs.items():
            if not isinstance(meta, dict):
                continue
            last_step = int(meta.get("last_extracted_step", -1))
            cons_step = int(meta.get("consolidated_step", -1))
            if cons_step >= last_step or meta.get("is_dream_run") or meta.get("is_subagent") or not meta.get("is_significant"):
                evictable.append((str(meta.get("updated_at") or ""), cid))
        evictable.sort()
        excess = len(convs) - MAX_LEDGER_CONVERSATIONS
        for _, cid in evictable[:excess]:
            dfile = digests_dir / f"{cid}.jsonl"
            if dfile.exists() and not dfile.is_symlink():
                try:
                    dfile.unlink()
                except OSError:
                    pass
            del convs[cid]

    return cleaned_digests


def _assert_no_dream_symlinks_in_rules(rules_dir: Path) -> Optional[str]:
    if not rules_dir.exists():
        return None
    if rules_dir.is_symlink():
        return f"Refusing to write: rules directory {rules_dir} is a symlink."
    for item in rules_dir.glob("dream-*.md"):
        if item.is_symlink():
            return f"Refusing to overwrite symlinked rule file: {item}"
    return None


def commit_staged_dream(
    staging_dir: Path,
    workspace_root: Optional[Path] = None,
    allow_empty_clear: bool = False,
) -> Dict[str, Any]:
    bundle_path = staging_dir / "dream_bundle.json"
    candidates_dir = staging_dir / "candidates"

    bundle: Dict[str, Any] = {}
    if bundle_path.exists():
        bundle = json.loads(bundle_path.read_text(encoding="utf-8"))

    ws = workspace_root
    if ws is None and bundle.get("workspace_root"):
        ws = Path(bundle["workspace_root"]).resolve()
    if ws is None:
        return {"ok": False, "error": "Could not determine workspace_root from --workspace or dream_bundle.json"}

    paths = ensure_dream_dirs(ws)
    sym_err = _assert_no_dream_symlinks_in_rules(paths["rules_dir"])
    if sym_err:
        return {"ok": False, "error": sym_err}

    with FileLock(paths["dream_run_lock_path"], timeout_sec=2.0):
        lint_res = lint_candidates(candidates_dir, ws, allow_empty_clear=allow_empty_clear)
        if not lint_res["ok"]:
            return {
                "ok": False,
                "error": "Candidate rules failed dream_lint validation; commit aborted.",
                "lint": lint_res,
            }

        now = utc_now()
        run_id = str(bundle.get("run_id") or now.strftime("%Y%m%dT%H%M%SZ"))
        snapshot_dir = paths["snapshots_dir"] / run_id
        suffix_counter = 1
        while snapshot_dir.exists():
            snapshot_dir = paths["snapshots_dir"] / f"{run_id}_{suffix_counter}"
            suffix_counter += 1
        snap_rules_dir = snapshot_dir / "rules"
        snap_rules_dir.mkdir(parents=True, exist_ok=True)

        existing_rules = load_existing_dream_rules(paths["rules_dir"])
        for fname, content in existing_rules.items():
            atomic_write_text(snap_rules_dir / fname, content)

        with FileLock(paths["lock_path"], timeout_sec=0.5):
            pre_ledger = load_ledger(ws)
            pre_cursors = {
                cid: int(meta.get("consolidated_step", -1))
                for cid, meta in pre_ledger.get("conversations", {}).items()
                if isinstance(meta, dict)
            }
            atomic_write_json(
                snapshot_dir / "snapshot_meta.json",
                {
                    "snapshot_id": snapshot_dir.name,
                    "created_at": format_iso_utc(now),
                    "previous_last_dream_at": pre_ledger.get("last_dream_at"),
                    "previous_last_dream_run_id": pre_ledger.get("last_dream_run_id"),
                    "previous_last_notified_at": pre_ledger.get("last_notified_at"),
                    "previous_last_notified_reason": pre_ledger.get("last_notified_reason"),
                    "previous_consolidated_cursors": pre_cursors,
                    "previous_rule_files": sorted(existing_rules.keys()),
                },
            )

        paths["rules_dir"].mkdir(parents=True, exist_ok=True)
        new_candidates: Dict[str, str] = {}
        for entry in sorted(candidates_dir.iterdir(), key=lambda p: p.name):
            if entry.is_file() and not entry.is_symlink() and FILENAME_RE.match(entry.name):
                new_candidates[entry.name] = entry.read_text(encoding="utf-8")

        for fname, content in new_candidates.items():
            atomic_write_text(paths["rules_dir"] / fname, content)

        removed_files: List[str] = []
        for old_fname in existing_rules:
            if old_fname not in new_candidates and FILENAME_RE.match(old_fname):
                target_rm = paths["rules_dir"] / old_fname
                if target_rm.exists() and not target_rm.is_symlink():
                    target_rm.unlink()
                    removed_files.append(old_fname)

        target_cursors = bundle.get("target_cursors") or {}
        with FileLock(paths["lock_path"], timeout_sec=0.5):
            ledger = load_ledger(ws)
            convs = ledger.setdefault("conversations", {})
            advanced_count = 0
            for cid, target_step in target_cursors.items():
                if cid in convs and isinstance(convs[cid], dict):
                    prev_cons = int(convs[cid].get("consolidated_step", -1))
                    next_cons = max(prev_cons, int(target_step))
                    if next_cons > prev_cons:
                        convs[cid]["consolidated_step"] = next_cons
                        advanced_count += 1
            ledger["last_dream_at"] = format_iso_utc(now)
            ledger["last_dream_run_id"] = snapshot_dir.name
            ledger["last_notified_at"] = None
            ledger["last_notified_reason"] = None
            ledger["notified_conversations"] = []
            gc_count = _gc_consolidated_digests_and_ledger(paths["digests_dir"], ledger, now)
            save_ledger(ws, ledger)

        _prune_old_snapshots(paths["snapshots_dir"], keep=MAX_SNAPSHOTS_RETAINED)

        return {
            "ok": True,
            "workspace_root": str(ws),
            "snapshot_id": snapshot_dir.name,
            "snapshot_dir": str(snapshot_dir),
            "written_files": sorted(new_candidates.keys()),
            "removed_files": sorted(removed_files),
            "diff_summary": lint_res["diff_summary"],
            "conversations_advanced": advanced_count,
            "stale_digests_pruned": gc_count,
        }


def rollback_dream(workspace_root: Path, snapshot_id: str = "latest") -> Dict[str, Any]:
    paths = ensure_dream_dirs(workspace_root)
    sym_err = _assert_no_dream_symlinks_in_rules(paths["rules_dir"])
    if sym_err:
        return {"ok": False, "error": sym_err}

    snaps_root = paths["snapshots_dir"]
    available = sorted([p for p in snaps_root.iterdir() if p.is_dir() and not p.is_symlink()], key=lambda p: p.name)
    if not available:
        return {"ok": False, "error": "No snapshots available for rollback."}

    if snapshot_id == "latest":
        chosen = available[-1]
    else:
        if "/" in snapshot_id or ".." in snapshot_id:
            return {"ok": False, "error": "Invalid snapshot_id."}
        chosen = snaps_root / snapshot_id
        if not chosen.exists() or not chosen.is_dir() or chosen.is_symlink():
            return {
                "ok": False,
                "error": f"Snapshot '{snapshot_id}' not found.",
                "available_snapshots": [p.name for p in available],
            }

    meta_path = chosen / "snapshot_meta.json"
    snap_rules_dir = chosen / "rules"
    if not meta_path.exists():
        return {"ok": False, "error": f"Corrupt snapshot '{chosen.name}': missing snapshot_meta.json"}

    with FileLock(paths["dream_run_lock_path"], timeout_sec=2.0):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        restored_rules: Dict[str, str] = {}
        if snap_rules_dir.exists():
            for f in sorted(snap_rules_dir.glob("dream-*.md")):
                if f.is_file() and not f.is_symlink() and FILENAME_RE.match(f.name):
                    restored_rules[f.name] = f.read_text(encoding="utf-8")

        paths["rules_dir"].mkdir(parents=True, exist_ok=True)
        current_dream_rules = load_existing_dream_rules(paths["rules_dir"])

        for fname, content in restored_rules.items():
            atomic_write_text(paths["rules_dir"] / fname, content)

        removed_during_rollback: List[str] = []
        for curr_fname in current_dream_rules:
            if curr_fname not in restored_rules and FILENAME_RE.match(curr_fname):
                target = paths["rules_dir"] / curr_fname
                if target.exists() and not target.is_symlink():
                    target.unlink()
                    removed_during_rollback.append(curr_fname)

        with FileLock(paths["lock_path"], timeout_sec=0.5):
            ledger = load_ledger(workspace_root)
            prev_cursors = meta.get("previous_consolidated_cursors") or {}
            convs = ledger.setdefault("conversations", {})
            for cid, step_val in prev_cursors.items():
                if cid in convs and isinstance(convs[cid], dict):
                    convs[cid]["consolidated_step"] = int(step_val)
            ledger["last_dream_at"] = meta.get("previous_last_dream_at")
            ledger["last_dream_run_id"] = meta.get("previous_last_dream_run_id")
            ledger["last_notified_at"] = meta.get("previous_last_notified_at")
            ledger["last_notified_reason"] = meta.get("previous_last_notified_reason")
            save_ledger(workspace_root, ledger)

    return {
        "ok": True,
        "rolled_back_from_snapshot": chosen.name,
        "restored_files": sorted(restored_rules.keys()),
        "removed_files": sorted(removed_during_rollback),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Commit or roll back Antigravity Dream rules.")
    parser.add_argument("--staging-dir", default=None, help="Staging run directory to commit")
    parser.add_argument("--workspace", default=None, help="Workspace root directory")
    parser.add_argument("--rollback", nargs="?", const="latest", default=None, help="Roll back to snapshot ID (default: latest)")
    parser.add_argument("--allow-empty-clear", action="store_true", help="Allow committing an empty candidates/ set")
    args = parser.parse_args()

    if args.rollback is not None:
        ws = resolve_workspace_root(explicit_workspace=args.workspace)
        if ws is None:
            sys.stdout.write(json.dumps({"ok": False, "error": "Pass --workspace /path/to/project for --rollback"}, indent=2) + "\n")
            return 1
        res = rollback_dream(ws, snapshot_id=args.rollback)
        sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
        return 0 if res["ok"] else 1

    if not args.staging_dir:
        sys.stdout.write(json.dumps({"ok": False, "error": "Either --staging-dir or --rollback is required"}, indent=2) + "\n")
        return 1

    ws_override = resolve_workspace_root(explicit_workspace=args.workspace) if args.workspace else None
    res = commit_staged_dream(
        Path(args.staging_dir).expanduser().resolve(),
        workspace_root=ws_override,
        allow_empty_clear=args.allow_empty_clear,
    )
    sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
