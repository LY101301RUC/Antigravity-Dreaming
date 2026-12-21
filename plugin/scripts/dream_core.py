#!/usr/bin/env python3
"""Core storage, locking, redaction, and threshold gating for antigravity-dream.

Compatible with Python 3.9+ using only the standard library.
"""
from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote, urlparse

SCHEMA_VERSION = 1
DREAM_SESSION_MARKER = "[antigravity-dream-run]"

DEFAULT_MIN_CONVERSATIONS = 20
DEFAULT_MIN_HOURS = 168.0  # 7 days
DEFAULT_FORCE_CONVERSATIONS = 40
DEFAULT_REMIND_COOLDOWN_HOURS = 24.0
MAX_NOTIFIED_HISTORY = 200

_SECRET_PATTERNS = [
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{16,}\b"), "[REDACTED_ANTHROPIC_KEY]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{28,}\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_PAT]"),
    (
        re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._\-+/=]{16,}"),
        r"\1 [REDACTED_BEARER_TOKEN]",
    ),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|secret|access[_-]?token|auth[_-]?token|csrf[_-]?token|password|passwd)"
            r"(\s*[:=]\s*['\"]?)[A-Za-z0-9._\-+/=]{10,}(['\"]?)"
        ),
        r"\1\2[REDACTED_SECRET]\3",
    ),
]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def format_iso_utc(dt: Optional[datetime] = None) -> str:
    target = dt if dt is not None else utc_now()
    return target.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso_utc(value: Optional[str]) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def redact_secrets(text: str) -> str:
    if not text:
        return text
    result = text
    for pattern, replacement in _SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def _normalize_candidate_path(raw: str) -> Optional[Path]:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.startswith("file://"):
        parsed = urlparse(cleaned)
        cleaned = unquote(parsed.path)
    expanded = os.path.expanduser(cleaned)
    try:
        return Path(expanded).resolve()
    except OSError:
        return None


def is_ephemeral_brain_path(path: Path) -> bool:
    """Return True if path lives inside Antigravity's per-conversation brain directory."""
    parts = path.parts
    for idx in range(len(parts) - 2):
        if parts[idx] == ".gemini" and parts[idx + 1].startswith("antigravity") and parts[idx + 2] == "brain":
            return True
    return False


def find_repo_or_workspace_root(start: Path) -> Path:
    """If start is inside a git repo, walk up to the git root; otherwise keep start."""
    curr = start if start.is_dir() else start.parent
    for candidate in [curr] + list(curr.parents):
        if (candidate / ".git").exists():
            return candidate
        if candidate == Path.home() or candidate == candidate.parent:
            break
    return curr


def resolve_workspace_root(
    workspace_paths: Optional[List[str]] = None,
    cwd: Optional[str] = None,
    explicit_workspace: Optional[str] = None,
    allow_global_fallback: bool = False,
) -> Optional[Path]:
    """Resolve the canonical workspace root for storing .agents/dream state.

    Returns None for ad-hoc conversations with no active workspace unless
    allow_global_fallback or DREAM_TRACK_GLOBAL=1 is set.
    """
    if explicit_workspace:
        explicit = _normalize_candidate_path(explicit_workspace)
        if explicit and explicit.exists():
            return explicit if explicit.is_dir() else explicit.parent

    if workspace_paths:
        for raw in workspace_paths:
            cand = _normalize_candidate_path(raw)
            if cand and cand.exists() and not is_ephemeral_brain_path(cand):
                return cand if cand.is_dir() else cand.parent

    if cwd:
        cand = _normalize_candidate_path(cwd)
        if cand and cand.exists() and not is_ephemeral_brain_path(cand):
            return find_repo_or_workspace_root(cand)

    track_global = allow_global_fallback or os.environ.get("DREAM_TRACK_GLOBAL") == "1"
    if track_global:
        fallback = Path.home() / ".gemini" / "antigravity" / "scratch" / ".antigravity-dream-global"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback

    return None


def get_dream_paths(workspace_root: Path) -> Dict[str, Path]:
    agents_dir = workspace_root / ".agents"
    dream_dir = agents_dir / "dream"
    return {
        "workspace_root": workspace_root,
        "agents_dir": agents_dir,
        "rules_dir": agents_dir / "rules",
        "dream_dir": dream_dir,
        "digests_dir": dream_dir / "digests",
        "snapshots_dir": dream_dir / "snapshots",
        "ledger_path": dream_dir / "ledger.json",
        "lock_path": dream_dir / ".state.lock",
        "dream_run_lock_path": dream_dir / "dream.lock",
        "gitignore_path": dream_dir / ".gitignore",
    }


def ensure_dream_dirs(workspace_root: Path) -> Dict[str, Path]:
    paths = get_dream_paths(workspace_root)
    paths["digests_dir"].mkdir(parents=True, exist_ok=True)
    paths["snapshots_dir"].mkdir(parents=True, exist_ok=True)
    gitignore = paths["gitignore_path"]
    if not gitignore.exists():
        atomic_write_text(gitignore, "*\n")
    return paths


class FileLock:
    """POSIX flock wrapper with bounded non-blocking retry."""

    def __init__(self, lock_path: Path, timeout_sec: float = 0.08) -> None:
        self.lock_path = lock_path
        self.timeout_sec = timeout_sec
        self._fd: Optional[int] = None

    def __enter__(self) -> "FileLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        deadline = time.monotonic() + max(0.0, self.timeout_sec)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self._fd = fd
                return self
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    os.close(fd)
                    raise
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise TimeoutError(f"Could not acquire lock {self.lock_path} within {self.timeout_sec}s")
                time.sleep(0.005)

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, str(path))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    serialized = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    atomic_write_text(path, serialized)


def new_empty_ledger(workspace_root: Path) -> Dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "workspace_root": str(workspace_root),
        "first_recorded_at": None,
        "last_dream_at": None,
        "last_dream_run_id": None,
        "last_notified_at": None,
        "last_notified_reason": None,
        "notified_conversations": [],
        "conversations": {},
    }


def load_ledger(workspace_root: Path) -> Dict[str, Any]:
    paths = get_dream_paths(workspace_root)
    ledger_path = paths["ledger_path"]
    if not ledger_path.exists():
        return new_empty_ledger(workspace_root)
    try:
        raw = json.loads(ledger_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return new_empty_ledger(workspace_root)
    except (OSError, json.JSONDecodeError):
        return new_empty_ledger(workspace_root)

    base = new_empty_ledger(workspace_root)
    base.update(raw)
    if not isinstance(base.get("conversations"), dict):
        base["conversations"] = {}
    if not isinstance(base.get("notified_conversations"), list):
        base["notified_conversations"] = []
    return base


def save_ledger(workspace_root: Path, ledger: Dict[str, Any]) -> None:
    paths = ensure_dream_dirs(workspace_root)
    notified = ledger.get("notified_conversations", [])
    if isinstance(notified, list) and len(notified) > MAX_NOTIFIED_HISTORY:
        ledger["notified_conversations"] = notified[-MAX_NOTIFIED_HISTORY:]
    atomic_write_json(paths["ledger_path"], ledger)


def get_thresholds() -> Dict[str, Any]:
    def _env_int(key: str, default: int) -> int:
        val = os.environ.get(key)
        if val is None:
            return default
        try:
            return max(1, int(val))
        except ValueError:
            return default

    def _env_float(key: str, default: float) -> float:
        val = os.environ.get(key)
        if val is None:
            return default
        try:
            return max(0.0, float(val))
        except ValueError:
            return default

    return {
        "min_conversations": _env_int("DREAM_MIN_CONVERSATIONS", DEFAULT_MIN_CONVERSATIONS),
        "min_hours": _env_float("DREAM_MIN_HOURS", DEFAULT_MIN_HOURS),
        "force_conversations": _env_int("DREAM_FORCE_CONVERSATIONS", DEFAULT_FORCE_CONVERSATIONS),
        "remind_cooldown_hours": _env_float("DREAM_REMIND_COOLDOWN_HOURS", DEFAULT_REMIND_COOLDOWN_HOURS),
    }


def list_pending_conversations(ledger: Dict[str, Any]) -> List[str]:
    """Return conversation IDs with unconsolidated significant updates, chronologically."""
    convs = ledger.get("conversations", {})
    pending: List[tuple[str, str]] = []
    for cid, meta in convs.items():
        if not isinstance(meta, dict):
            continue
        if meta.get("is_dream_run"):
            continue
        if not meta.get("is_significant"):
            continue
        last_step = int(meta.get("last_extracted_step", -1))
        cons_step = int(meta.get("consolidated_step", -1))
        if last_step > cons_step:
            pending.append((str(meta.get("updated_at") or ""), cid))
    pending.sort()
    return [cid for _, cid in pending]


def evaluate_dream_gate(
    ledger: Dict[str, Any],
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Evaluate whether a Dream consolidation reminder is due."""
    now = now_utc if now_utc is not None else utc_now()
    thresholds = get_thresholds()
    min_convs = thresholds["min_conversations"]
    min_hours = thresholds["min_hours"]
    force_convs = thresholds["force_conversations"]
    cooldown_hours = thresholds["remind_cooldown_hours"]

    pending_ids = list_pending_conversations(ledger)
    pending_count = len(pending_ids)

    anchor_dt = parse_iso_utc(ledger.get("last_dream_at"))
    if anchor_dt is None:
        convs = ledger.get("conversations", {})
        earliest: Optional[datetime] = None
        for cid in pending_ids:
            dt = parse_iso_utc(convs.get(cid, {}).get("first_seen_at"))
            if dt is not None and (earliest is None or dt < earliest):
                earliest = dt
        anchor_dt = earliest or parse_iso_utc(ledger.get("first_recorded_at"))

    if anchor_dt is None:
        elapsed_hours = 0.0
    else:
        elapsed_hours = max(0.0, (now - anchor_dt).total_seconds() / 3600.0)

    due = False
    reason = "below_threshold"
    if pending_count >= force_convs:
        due = True
        reason = "force_conversation_cap"
    elif pending_count >= min_convs and elapsed_hours >= min_hours:
        due = True
        reason = "dual_threshold_met"

    # Cooldown check: suppress repeated notices within cooldown window unless escalated to force_conversation_cap
    cooldown_active = False
    last_notif_dt = parse_iso_utc(ledger.get("last_notified_at"))
    if due and last_notif_dt is not None and cooldown_hours > 0:
        since_notif_h = max(0.0, (now - last_notif_dt).total_seconds() / 3600.0)
        prev_reason = ledger.get("last_notified_reason")
        escalated_to_force = (reason == "force_conversation_cap" and prev_reason != "force_conversation_cap")
        if since_notif_h < cooldown_hours and not escalated_to_force:
            cooldown_active = True

    return {
        "due": due,
        "should_notify": bool(due and not cooldown_active),
        "cooldown_active": cooldown_active,
        "reason": reason,
        "pending_conversations": pending_count,
        "pending_conversation_ids": pending_ids,
        "elapsed_hours": round(elapsed_hours, 2),
        "min_conversations": min_convs,
        "min_hours": min_hours,
        "force_conversations": force_convs,
        "remind_cooldown_hours": cooldown_hours,
    }
