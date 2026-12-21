#!/usr/bin/env python3
"""Validate and deploy the antigravity-dream plugin bundle.

Checks plugin.json whitelist keys, hooks.json structure/timeouts/commands,
SKILL.md presence, and Python 3.9 syntax compilation before syncing files.
"""
from __future__ import annotations

import argparse
import json
import os
import py_compile
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List

ALLOWED_PLUGIN_KEYS = {
    "name",
    "displayName",
    "version",
    "description",
    "logo",
    "suggestedPrompts",
    "author",
    "homepage",
    "repository",
    "disabled",
}

FLAT_HOOK_EVENTS = {"SessionStart", "PreInvocation", "PostInvocation", "Stop"}
GROUPED_HOOK_EVENTS = {"PreToolUse", "PostToolUse"}
ALL_HOOK_EVENTS = FLAT_HOOK_EVENTS | GROUPED_HOOK_EVENTS


def validate_plugin_bundle(plugin_dir: Path) -> List[str]:
    errors: List[str] = []

    manifest_path = plugin_dir / "plugin.json"
    if not manifest_path.exists():
        errors.append(f"Missing plugin.json at {manifest_path}")
    else:
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict):
                errors.append("plugin.json root must be a JSON object")
            else:
                unknown = set(manifest.keys()) - ALLOWED_PLUGIN_KEYS
                if unknown:
                    errors.append(f"plugin.json contains unsupported top-level keys: {sorted(unknown)}")
                if not manifest.get("name"):
                    errors.append("plugin.json missing required 'name'")
                prompts = manifest.get("suggestedPrompts")
                if prompts is not None:
                    if not isinstance(prompts, list) or len(prompts) > 3:
                        errors.append("plugin.json 'suggestedPrompts' must be a list of at most 3 strings")
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid JSON in plugin.json: {exc}")

    hooks_path = plugin_dir / "hooks.json"
    if not hooks_path.exists():
        errors.append(f"Missing hooks.json at plugin root {hooks_path}")
    else:
        try:
            hooks_cfg = json.loads(hooks_path.read_text(encoding="utf-8"))
            if not isinstance(hooks_cfg, dict) or not hooks_cfg:
                errors.append("hooks.json root must be a non-empty JSON object keyed by hook name")
            else:
                for hook_group_name, group_spec in hooks_cfg.items():
                    if not isinstance(group_spec, dict):
                        errors.append(f"hooks.json[{hook_group_name}] must be an object")
                        continue
                    for key, val in group_spec.items():
                        if key == "enabled":
                            if not isinstance(val, bool):
                                errors.append(f"hooks.json[{hook_group_name}].enabled must be boolean")
                            continue
                        if key not in ALL_HOOK_EVENTS:
                            errors.append(f"Unsupported hook event '{key}' in hooks.json[{hook_group_name}]")
                            continue
                        if not isinstance(val, list):
                            errors.append(f"Event '{key}' must map to a list")
                            continue
                        handlers: List[Dict[str, Any]] = []
                        if key in FLAT_HOOK_EVENTS:
                            for idx, item in enumerate(val):
                                if not isinstance(item, dict) or "hooks" in item:
                                    errors.append(f"Flat event '{key}[{idx}]' must be a direct handler object")
                                else:
                                    handlers.append(item)
                        else:
                            for idx, grp in enumerate(val):
                                if not isinstance(grp, dict) or not isinstance(grp.get("hooks"), list):
                                    errors.append(f"Grouped event '{key}[{idx}]' must wrap handlers in 'hooks'")
                                else:
                                    handlers.extend(h for h in grp["hooks"] if isinstance(h, dict))
                        for h in handlers:
                            htype = h.get("type", "command")
                            if htype != "command":
                                errors.append(f"Unsupported handler type '{htype}' (only 'command' supported)")
                            cmd = h.get("command")
                            if not isinstance(cmd, str) or not cmd.strip():
                                errors.append(f"Handler in '{key}' missing non-empty 'command'")
                            else:
                                for token in cmd.split():
                                    if token.startswith("./"):
                                        rel_target = plugin_dir / token[2:]
                                        if not rel_target.exists():
                                            errors.append(f"Hook command references missing file: {rel_target}")
                            timeout = h.get("timeout", 30)
                            if not isinstance(timeout, int) or timeout < 1 or timeout > 120:
                                errors.append(
                                    f"Hook timeout '{timeout}' invalid; Antigravity expects seconds (1..120)"
                                )
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid JSON in hooks.json: {exc}")

    skill_md = plugin_dir / "skills" / "dream" / "SKILL.md"
    if not skill_md.exists():
        errors.append(f"Missing required skill manifest: {skill_md}")

    for py_file in sorted(plugin_dir.rglob("*.py")):
        try:
            py_compile.compile(str(py_file), doraise=True)
        except py_compile.PyCompileError as exc:
            errors.append(f"Python syntax check failed for {py_file}: {exc}")

    return errors


def deploy_plugin(plugin_dir: Path, target_dir: Path, dry_run: bool = False) -> Dict[str, Any]:
    errors = validate_plugin_bundle(plugin_dir)
    if errors:
        return {"ok": False, "errors": errors, "files": []}

    files_to_copy: List[str] = []
    for src in sorted(plugin_dir.rglob("*")):
        if src.is_dir():
            continue
        if "__pycache__" in src.parts or src.suffix in (".pyc", ".pyo") or src.name == ".DS_Store":
            continue
        rel = src.relative_to(plugin_dir)
        files_to_copy.append(str(rel))

    if not dry_run:
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        staging = target_dir.parent / f".{target_dir.name}.staging"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)
        for rel_str in files_to_copy:
            src_file = plugin_dir / rel_str
            dst_file = staging / rel_str
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_file, dst_file)
            if dst_file.suffix == ".py":
                os.chmod(dst_file, 0o755)
        backup = target_dir.parent / f".{target_dir.name}.old"
        if backup.exists():
            shutil.rmtree(backup)
        if target_dir.exists():
            os.replace(str(target_dir), str(backup))
        os.replace(str(staging), str(target_dir))
        if backup.exists():
            shutil.rmtree(backup)

    return {
        "ok": True,
        "dry_run": dry_run,
        "target_dir": str(target_dir),
        "files": files_to_copy,
    }


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    default_src = repo_root / "plugin"
    default_dst = Path.home() / ".gemini" / "config" / "plugins" / "antigravity-dream"

    parser = argparse.ArgumentParser(description="Validate and deploy antigravity-dream plugin.")
    parser.add_argument("--source", default=str(default_src), help="Plugin bundle source directory")
    parser.add_argument("--target", default=str(default_dst), help="Target plugin directory")
    parser.add_argument("--dry-run", action="store_true", help="Validate only without writing target")
    args = parser.parse_args()

    res = deploy_plugin(Path(args.source).resolve(), Path(args.target).expanduser().resolve(), dry_run=args.dry_run)
    sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
