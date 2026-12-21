#!/usr/bin/env python3
"""Deterministic 6-check linter with 3-strike anti-spinning circuit breaker.

Checks:
1. Namespace, symlink ban & filename safety (dream-index.md, dream-glob-*.md, dream-topic-*.md)
2. Antigravity YAML frontmatter, trigger contract & non-empty body
3. Line & byte budgets (index <=120 lines & <=6KB; per-file <=20KB; total <=36KB)
4. Workspace file-path reality grounding (detects dead/missing local file references)
5. Zero residual relative date terms (e.g. 昨天/上周/yesterday/last week)
6. Zero leaked secrets/credentials

Anti-spinning safeguard:
- CLI invocations track attempts in <staging_dir>/.lint_attempts.json.
- After MAX_LINT_ATTEMPTS (3) failed invocations, trips circuit_breaker_tripped=true
  and exits code 2, instructing the agent to stop retrying immediately.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import unquote, urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dream_core import atomic_write_json, get_dream_paths, redact_secrets, resolve_workspace_root  # noqa: E402
from prepare_dream import load_existing_dream_rules  # noqa: E402

FILENAME_RE = re.compile(r"^dream-(index|glob-[a-z0-9][a-z0-9_\-]*|topic-[a-z0-9][a-z0-9_\-]*)\.md$")
ALLOWED_FRONTMATTER_KEYS = {"trigger", "description", "globs"}

MAX_INDEX_LINES = 120
MAX_INDEX_BYTES = 6000
MAX_SINGLE_FILE_BYTES = 12000
MAX_TOTAL_BYTES = 24000
MAX_LINT_ATTEMPTS = 3

_RELATIVE_DATE_PATTERNS = [
    re.compile(r"(昨天|前天|明天|后天|昨晚|今早|上周|上个月|下周|前几天|最近几天|刚才)"),
    re.compile(
        r"(?i)\b(yesterday|tomorrow|last\s+week|next\s+week|last\s+month|"
        r"a\s+few\s+days\s+ago|earlier\s+today|last\s+night|two\s+days\s+ago)\b"
    ),
]

_FILE_LINK_RE = re.compile(r"\[[^\]]+\]\((file://[^)#\s]+)(?:#[^)]*)?\)")
_BACKTICK_RE = re.compile(r"`([^`\n]{2,180})`")
_FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)

_KNOWN_PATH_EXTS = {
    ".py", ".js", ".ts", ".tsx", ".jsx", ".rs", ".go", ".java", ".c", ".cpp", ".h",
    ".md", ".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".sh", ".zsh",
    ".do", ".dta", ".R", ".r", ".jl", ".tex", ".bib", ".docx", ".pdf", ".csv", ".sql",
    ".html", ".css", ".scss",
}


def parse_frontmatter(content: str) -> Tuple[Optional[Dict[str, str]], str, Optional[str]]:
    """Parse strict Antigravity YAML frontmatter block without external PyYAML dependency."""
    if content.startswith("\ufeff"):
        return None, content, "UTF-8 BOM detected at start of file; save plain UTF-8 starting directly with '---'"
    if not content.startswith("---\n") and not content.startswith("---\r\n"):
        return None, content, "Missing leading YAML frontmatter delimiter '---' on line 1"

    lines = content.splitlines(keepends=True)
    end_idx: Optional[int] = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        return None, content, "Unclosed YAML frontmatter block (missing closing '---')"

    fm: Dict[str, str] = {}
    current_key: Optional[str] = None
    multiline_buf: List[str] = []

    def _commit_multiline() -> None:
        nonlocal current_key, multiline_buf
        if current_key is not None:
            fm[current_key] = " ".join(s.strip() for s in multiline_buf if s.strip())
            current_key = None
            multiline_buf = []

    for line_pos in range(1, end_idx):
        raw_line = lines[line_pos]
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- "):
            return (
                None,
                content,
                "YAML list items ('- ...') are not supported in rule frontmatter; use comma-separated string e.g. globs: \"*.py, *.do\"",
            )
        if current_key is not None and (raw_line.startswith("  ") or raw_line.startswith("\t")):
            multiline_buf.append(stripped)
            continue
        _commit_multiline()
        if ":" not in raw_line:
            return None, content, f"Malformed frontmatter line: {stripped}"
        key, val = raw_line.split(":", 1)
        key = key.strip()
        val = val.strip()
        if key not in ALLOWED_FRONTMATTER_KEYS:
            return None, content, f"Unsupported frontmatter key '{key}' (allowed: {sorted(ALLOWED_FRONTMATTER_KEYS)})"
        if val in (">", ">-", "|", "|-"):
            current_key = key
            multiline_buf = []
        elif val == "":
            # Check if followed by YAML list items ('- ...')
            for look_pos in range(line_pos + 1, end_idx):
                look_s = lines[look_pos].strip()
                if not look_s or look_s.startswith("#"):
                    continue
                if look_s.startswith("- "):
                    return (
                        None,
                        content,
                        f"YAML list items ('- ...') under '{key}' are not supported; use comma-separated string e.g. globs: \"*.py, *.do\"",
                    )
                break
            return None, content, f"Frontmatter key '{key}' has empty value (if multiline, use '{key}: >-')"
        else:
            if len(val) >= 2 and ((val[0] == '"' and val[-1] == '"') or (val[0] == "'" and val[-1] == "'")):
                val = val[1:-1]
            fm[key] = val

    _commit_multiline()
    body = "".join(lines[end_idx + 1 :])
    return fm, body, None


def _extract_candidate_paths(body: str, workspace_root: Path) -> List[Tuple[str, Path]]:
    """Extract verifiable workspace file paths from prose, avoiding ratios like VA/H."""
    stripped_body = _FENCED_CODE_RE.sub("", body)
    ws_resolved = workspace_root.resolve()
    top_dirs = (
        {p.name for p in ws_resolved.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith(".")}
        if ws_resolved.exists()
        else set()
    )
    top_dirs.update({".agents", ".github", ".vscode"})

    checked: List[Tuple[str, Path]] = []

    for match in _FILE_LINK_RE.finditer(stripped_body):
        uri = match.group(1)
        parsed = urlparse(uri)
        local_path = Path(unquote(parsed.path))
        try:
            resolved = local_path.resolve()
            resolved.relative_to(ws_resolved)
            checked.append((uri, resolved))
        except Exception:
            continue

    for match in _BACKTICK_RE.finditer(stripped_body):
        token = match.group(1).strip()
        if not token or " " in token or any(ch in token for ch in ("*", "?", "<", ">", "$", "|", "=", ":", ";")):
            continue
        if token.startswith(("-", "http", "~")):
            continue

        clean_token = token.split("#", 1)[0]
        if clean_token.startswith("/"):
            cand_abs = Path(clean_token)
            try:
                cand_abs.resolve().relative_to(ws_resolved)
                checked.append((token, cand_abs))
            except Exception:
                continue
            continue

        if "/" not in clean_token:
            continue

        clean_rel = clean_token[2:] if clean_token.startswith("./") else clean_token
        clean_rel_stripped = clean_rel.rstrip("/")
        if not clean_rel_stripped or ".." in clean_rel_stripped.split("/"):
            continue
        parts = clean_rel_stripped.split("/")
        first_seg = parts[0]
        # Skip candidate dream-*.md self-references (not committed to .agents/rules/ yet!)
        if clean_rel_stripped.startswith(".agents/rules/dream-"):
            continue
        ext = Path(clean_rel_stripped).suffix

        looks_like_path = (
            clean_token.startswith("./")
            or first_seg in top_dirs
            or (ext in _KNOWN_PATH_EXTS and len(parts) >= 2)
        )
        if looks_like_path:
            checked.append((token, ws_resolved / clean_rel_stripped))

    return checked


def compute_diff_summary(
    existing_rules: Dict[str, str],
    candidate_rules: Dict[str, str],
) -> Dict[str, List[str]]:
    added = sorted(k for k in candidate_rules if k not in existing_rules)
    removed = sorted(k for k in existing_rules if k not in candidate_rules)
    modified = sorted(
        k for k in candidate_rules if k in existing_rules and candidate_rules[k] != existing_rules[k]
    )
    unchanged = sorted(
        k for k in candidate_rules if k in existing_rules and candidate_rules[k] == existing_rules[k]
    )
    return {
        "added": added,
        "modified": modified,
        "removed": removed,
        "unchanged": unchanged,
    }


def lint_candidates(
    candidates_dir: Path,
    workspace_root: Path,
    allow_empty_clear: bool = False,
) -> Dict[str, Any]:
    errors: List[Dict[str, Any]] = []
    warnings: List[str] = []

    if not candidates_dir.exists() or not candidates_dir.is_dir() or candidates_dir.is_symlink():
        return {
            "ok": False,
            "errors": [{"file": str(candidates_dir), "check": "directory", "message": "Invalid candidates directory"}],
            "warnings": [],
            "stats": {},
            "diff_summary": {},
        }

    all_entries = sorted(candidates_dir.iterdir(), key=lambda p: p.name)
    candidate_contents: Dict[str, str] = {}
    total_bytes = 0

    for entry in all_entries:
        if entry.name.startswith("."):
            continue
        if entry.is_symlink():
            errors.append(
                {
                    "file": entry.name,
                    "check": "namespace",
                    "message": "Symlinks are strictly forbidden inside candidates/.",
                }
            )
            continue
        if entry.is_dir():
            errors.append(
                {
                    "file": entry.name,
                    "check": "namespace",
                    "message": "Subdirectories are forbidden inside candidates/; all rules must be flat dream-*.md files.",
                }
            )
            continue
        if not FILENAME_RE.match(entry.name):
            errors.append(
                {
                    "file": entry.name,
                    "check": "namespace",
                    "message": (
                        "Invalid filename. Only 'dream-index.md', 'dream-glob-<slug>.md', "
                        "or 'dream-topic-<slug>.md' (lowercase alphanumeric/hyphen) are permitted."
                    ),
                }
            )
            continue

        content = entry.read_text(encoding="utf-8")
        candidate_contents[entry.name] = content
        raw_bytes = len(content.encode("utf-8"))
        line_count = len(content.splitlines())
        total_bytes += raw_bytes

        if entry.name == "dream-index.md":
            if line_count > MAX_INDEX_LINES:
                errors.append(
                    {
                        "file": entry.name,
                        "check": "budget",
                        "message": f"dream-index.md has {line_count} lines (limit: {MAX_INDEX_LINES}). Move detail to dream-topic-*.md.",
                    }
                )
            if raw_bytes > MAX_INDEX_BYTES:
                errors.append(
                    {
                        "file": entry.name,
                        "check": "budget",
                        "message": f"dream-index.md is {raw_bytes} bytes (limit: {MAX_INDEX_BYTES} bytes).",
                    }
                )
        else:
            if raw_bytes > MAX_SINGLE_FILE_BYTES:
                errors.append(
                    {
                        "file": entry.name,
                        "check": "budget",
                        "message": f"{entry.name} is {raw_bytes} bytes (limit: {MAX_SINGLE_FILE_BYTES} bytes).",
                    }
                )

        fm, body, fm_err = parse_frontmatter(content)
        if fm_err or fm is None:
            errors.append({"file": entry.name, "check": "frontmatter", "message": fm_err or "Invalid frontmatter"})
            continue

        substantive_body = "\n".join(
            ln for ln in body.splitlines() if ln.strip() and not ln.strip().startswith("<!--")
        ).strip()
        if len(substantive_body) < 10:
            errors.append(
                {
                    "file": entry.name,
                    "check": "completeness",
                    "message": f"{entry.name} has an empty or trivial body; omit the file instead of creating a stub.",
                }
            )

        trigger = fm.get("trigger", "")
        desc = fm.get("description", "").strip()
        globs = fm.get("globs", "").strip()

        if entry.name == "dream-index.md":
            if trigger != "always_on":
                errors.append(
                    {
                        "file": entry.name,
                        "check": "frontmatter",
                        "message": f"dream-index.md must declare 'trigger: always_on' (got '{trigger}').",
                    }
                )
            if not desc:
                errors.append(
                    {"file": entry.name, "check": "frontmatter", "message": "dream-index.md requires a non-empty 'description'."}
                )
        elif entry.name.startswith("dream-glob-"):
            if trigger != "glob":
                errors.append(
                    {
                        "file": entry.name,
                        "check": "frontmatter",
                        "message": f"{entry.name} must declare 'trigger: glob' (got '{trigger}').",
                    }
                )
            if not globs:
                errors.append(
                    {"file": entry.name, "check": "frontmatter", "message": f"{entry.name} requires a non-empty 'globs' field."}
                )
            if not desc:
                errors.append(
                    {"file": entry.name, "check": "frontmatter", "message": f"{entry.name} requires a non-empty 'description'."}
                )
        elif entry.name.startswith("dream-topic-"):
            if trigger != "model_decision":
                errors.append(
                    {
                        "file": entry.name,
                        "check": "frontmatter",
                        "message": f"{entry.name} must declare 'trigger: model_decision' (got '{trigger}').",
                    }
                )
            if len(desc) < 10:
                errors.append(
                    {
                        "file": entry.name,
                        "check": "frontmatter",
                        "message": f"{entry.name} requires a specific 'description' (>=10 chars) so progressive disclosure can route it.",
                    }
                )

        for lno, raw_line in enumerate(content.splitlines(), start=1):
            if redact_secrets(raw_line) != raw_line:
                errors.append(
                    {
                        "file": entry.name,
                        "line": lno,
                        "check": "secrets",
                        "message": f"Line {lno} matches a secret/credential pattern. Redact or remove it.",
                    }
                )

        fm_lines_offset = len(content.splitlines()) - len(body.splitlines())
        for offset_idx, body_line in enumerate(body.splitlines(), start=1):
            actual_line = fm_lines_offset + offset_idx
            for pat in _RELATIVE_DATE_PATTERNS:
                m = pat.search(body_line)
                if m:
                    errors.append(
                        {
                            "file": entry.name,
                            "line": actual_line,
                            "check": "relative_date",
                            "message": (
                                f"Line {actual_line} contains relative time term '{m.group(0)}'. "
                                "Convert to an absolute YYYY-MM-DD date."
                            ),
                        }
                    )
                    break

        for display_token, target_path in _extract_candidate_paths(body, workspace_root):
            if not target_path.exists():
                errors.append(
                    {
                        "file": entry.name,
                        "check": "dead_path",
                        "message": (
                            f"Referenced workspace path `{display_token}` does not exist at {target_path}. "
                            "Verify against current workspace tree or remove stale path."
                        ),
                    }
                )

    if not candidate_contents and not allow_empty_clear:
        errors.append(
            {
                "file": "candidates/",
                "check": "completeness",
                "message": "No candidate dream-*.md files found in candidates/. Pass --allow-empty-clear only if intentionally wiping all dream rules.",
            }
        )
    elif candidate_contents and "dream-index.md" not in candidate_contents:
        errors.append(
            {
                "file": "dream-index.md",
                "check": "completeness",
                "message": "dream-index.md is required whenever candidate dream rules are present.",
            }
        )

    if total_bytes > MAX_TOTAL_BYTES:
        errors.append(
            {
                "file": "candidates/",
                "check": "budget",
                "message": f"Aggregate candidate rules size is {total_bytes} bytes (limit: {MAX_TOTAL_BYTES} bytes).",
            }
        )

    paths = get_dream_paths(workspace_root)
    existing_rules = load_existing_dream_rules(paths["rules_dir"])
    diff_summary = compute_diff_summary(existing_rules, candidate_contents)

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "stats": {
            "file_count": len(candidate_contents),
            "total_bytes": total_bytes,
            "files": {
                k: {"lines": len(v.splitlines()), "bytes": len(v.encode("utf-8"))}
                for k, v in candidate_contents.items()
            },
        },
        "diff_summary": diff_summary,
    }


def _update_circuit_breaker(run_dir: Path, passed: bool) -> Dict[str, Any]:
    state_file = run_dir / ".lint_attempts.json"
    attempts = 0
    if state_file.exists():
        try:
            attempts = int(json.loads(state_file.read_text(encoding="utf-8")).get("attempts", 0))
        except Exception:
            attempts = 0

    if passed:
        if state_file.exists():
            try:
                state_file.unlink()
            except OSError:
                pass
        return {"attempt": attempts + 1, "max_attempts": MAX_LINT_ATTEMPTS, "circuit_breaker_tripped": False}

    attempts += 1
    atomic_write_json(state_file, {"attempts": attempts})
    tripped = attempts >= MAX_LINT_ATTEMPTS
    info: Dict[str, Any] = {
        "attempt": attempts,
        "max_attempts": MAX_LINT_ATTEMPTS,
        "circuit_breaker_tripped": tripped,
    }
    if tripped:
        info["abort_required"] = True
        info["abort_message"] = (
            f"HARD STOP: dream_lint failed {attempts}/{MAX_LINT_ATTEMPTS} times on this staging directory. "
            "Do NOT retry again; report the unresolved errors to the user immediately and stop."
        )
    return info


def main() -> int:
    parser = argparse.ArgumentParser(description="Lint staged Antigravity Dream candidate rule files.")
    parser.add_argument("--staging-dir", required=True, help="Staging run directory (containing dream_bundle.json and candidates/)")
    parser.add_argument("--workspace", default=None, help="Explicit workspace root override")
    parser.add_argument("--allow-empty-clear", action="store_true", help="Allow empty candidates/ to clear all dream-*.md rules")
    args = parser.parse_args()

    staging_dir = Path(args.staging_dir).expanduser().resolve()
    run_dir = staging_dir.parent if staging_dir.name == "candidates" else staging_dir
    candidates_dir = staging_dir if staging_dir.name == "candidates" else (staging_dir / "candidates")
    bundle_path = run_dir / "dream_bundle.json"

    # Check if circuit breaker was ALREADY tripped before running
    cb_file = run_dir / ".lint_attempts.json"
    if cb_file.exists():
        try:
            prior_attempts = int(json.loads(cb_file.read_text(encoding="utf-8")).get("attempts", 0))
        except Exception:
            prior_attempts = 0
        if prior_attempts >= MAX_LINT_ATTEMPTS:
            sys.stdout.write(
                json.dumps(
                    {
                        "ok": False,
                        "circuit_breaker_tripped": True,
                        "abort_required": True,
                        "attempt": prior_attempts,
                        "max_attempts": MAX_LINT_ATTEMPTS,
                        "abort_message": (
                            f"HARD STOP: Circuit breaker already tripped ({prior_attempts}/{MAX_LINT_ATTEMPTS} failed attempts). "
                            "Do NOT invoke dream_lint.py again on this run; report to user and stop."
                        ),
                        "errors": [{"check": "circuit_breaker", "message": "Max lint retry limit exceeded."}],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n"
            )
            return 2

    ws_root: Optional[Path] = None
    if args.workspace:
        ws_root = resolve_workspace_root(explicit_workspace=args.workspace)
    elif bundle_path.exists():
        try:
            bundle = json.loads(bundle_path.read_text(encoding="utf-8"))
            ws_root = resolve_workspace_root(explicit_workspace=bundle.get("workspace_root"))
        except Exception:
            ws_root = None

    if ws_root is None:
        sys.stdout.write(json.dumps({"ok": False, "errors": [{"check": "workspace", "message": "Could not resolve workspace_root"}]}, indent=2) + "\n")
        return 1

    res = lint_candidates(candidates_dir, ws_root, allow_empty_clear=args.allow_empty_clear)
    cb_info = _update_circuit_breaker(run_dir, passed=res["ok"])
    res.update(cb_info)
    sys.stdout.write(json.dumps(res, ensure_ascii=False, indent=2) + "\n")
    if res["ok"]:
        return 0
    return 2 if cb_info.get("circuit_breaker_tripped") else 1


if __name__ == "__main__":
    raise SystemExit(main())
