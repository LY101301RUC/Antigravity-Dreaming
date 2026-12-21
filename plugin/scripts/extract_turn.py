#!/usr/bin/env python3
"""Incremental O(delta-bytes) micro-digest extractor for Antigravity transcripts.

Features:
- Byte-offset seeking (`last_byte_offset`) so 50MB transcripts still parse in ~2ms
- Mid-flush partial-line safety (never advances byte offset across incomplete lines)
- 2MB per-invocation read cap & 64KB per-conversation digest cap
- Subagent exclusion (requires explicit user input, ignoring AGENT/SUBAGENT/SYSTEM runs)
- Secret redaction & self-run ([antigravity-dream-run]) exclusion
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from dream_core import (
    DREAM_SESSION_MARKER,
    ensure_dream_dirs,
    format_iso_utc,
    load_ledger,
    redact_secrets,
    save_ledger,
)

_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_METADATA_BLOCK_RE = re.compile(
    r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>.*?"
    r"</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE|SYSTEM_MESSAGE)>",
    re.DOTALL,
)

_DREAM_SCRIPT_MARKERS = (
    "prepare_dream.py",
    "dream_lint.py",
    "commit_dream.py",
    DREAM_SESSION_MARKER,
)
_DREAM_USER_CMD_RE = re.compile(
    r"(?i)(?:^|\s)(?:/dream\b|运行\s*dream\b|强制运行\s*dream\b|回滚\s*dream\b|查看.{0,12}dream.{0,12}状态)"
)

_NON_USER_SOURCES = {"SUBAGENT", "AGENT", "SYSTEM", "AUTOMATION", "BACKGROUND"}
_WRITE_TOOLS = {"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"}
_COMMAND_TOOLS = {"run_command"}

MAX_USER_CHARS = 1000
MAX_CONCLUSION_CHARS = 800
MAX_CMD_CHARS = 220
MAX_ERR_CHARS = 220
MAX_READ_BYTES_PER_STOP = 2 * 1024 * 1024  # 2 MB hard cap per Stop hook invocation
MAX_DIGEST_BYTES_PER_CONV = 64 * 1024  # 64 KB cap per conversation digest file


def decode_tool_arg(value: Any) -> Any:
    """Unwrap Antigravity transcript tool_calls args, which often double-JSON-encode values."""
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if len(stripped) >= 2 and (
        (stripped[0] == '"' and stripped[-1] == '"')
        or (stripped[0] == "{" and stripped[-1] == "}")
        or (stripped[0] == "[" and stripped[-1] == "]")
    ):
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            return value
    return value


def extract_user_text(raw_content: str) -> str:
    if not raw_content:
        return ""
    match = _USER_REQUEST_RE.search(raw_content)
    if match:
        cleaned = match.group(1).strip()
    else:
        cleaned = _METADATA_BLOCK_RE.sub("", raw_content).strip()
    cleaned = redact_secrets(cleaned)
    if len(cleaned) > MAX_USER_CHARS:
        cleaned = cleaned[:MAX_USER_CHARS] + "...[truncated]"
    return cleaned


def _normalize_rel_path(raw_path: str, workspace_root: Path) -> str:
    if not raw_path:
        return ""
    try:
        resolved = Path(raw_path).expanduser().resolve()
        ws_resolved = workspace_root.resolve()
        rel = resolved.relative_to(ws_resolved)
        return str(rel)
    except Exception:
        return raw_path


def _truncate_text(text: str, limit: int) -> str:
    cleaned = redact_secrets(text.strip())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + "...[truncated]"


def _is_dream_signal(text: str) -> bool:
    if not text:
        return False
    if any(marker in text for marker in _DREAM_SCRIPT_MARKERS):
        return True
    return bool(_DREAM_USER_CMD_RE.search(text))


def _summarize_generic_error(step: Dict[str, Any]) -> Optional[str]:
    status = str(step.get("status") or "")
    exit_code = step.get("exit_code")
    err_field = step.get("error")
    if status != "ERROR" and (exit_code is None or exit_code == 0) and not err_field:
        return None
    if err_field:
        return _truncate_text(str(err_field), MAX_ERR_CHARS)
    content = str(step.get("content") or "")
    lines = [
        ln.strip()
        for ln in content.splitlines()
        if ln.strip() and not ln.startswith(("Created At:", "Completed At:"))
    ]
    snippet = " | ".join(lines[:3]) if lines else f"status={status} exit_code={exit_code}"
    return _truncate_text(snippet, MAX_ERR_CHARS)


def parse_new_transcript_steps(
    transcript_path: Path,
    last_extracted_step: int,
    last_byte_offset: int = 0,
) -> Tuple[List[Dict[str, Any]], int, int]:
    """Read steps strictly > last_extracted_step using O(delta-bytes) byte-offset seeking.

    Never advances safe_byte_offset across an incomplete (non-newline-terminated) line.
    Returns (steps, new_max_step, new_safe_byte_offset).
    """
    if not transcript_path.exists() or transcript_path.is_symlink():
        return [], last_extracted_step, 0

    steps: List[Dict[str, Any]] = []
    max_step = last_extracted_step

    with transcript_path.open("rb") as fh:
        file_size = os.fstat(fh.fileno()).st_size
        if file_size == 0:
            return [], last_extracted_step, 0

        seek_pos = 0
        if 0 < last_byte_offset <= file_size:
            # Verify previous offset sits right after a newline boundary
            fh.seek(last_byte_offset - 1)
            prev_byte = fh.read(1)
            if prev_byte == b"\n":
                if last_byte_offset == file_size:
                    return [], last_extracted_step, last_byte_offset
                seek_pos = last_byte_offset
            else:
                seek_pos = 0

        # If remaining delta exceeds MAX_READ_BYTES_PER_STOP, jump to last 2MB aligned to newline
        remaining = file_size - seek_pos
        if remaining > MAX_READ_BYTES_PER_STOP:
            seek_pos = file_size - MAX_READ_BYTES_PER_STOP
            fh.seek(seek_pos)
            chunk = fh.read(MAX_READ_BYTES_PER_STOP)
            first_nl = chunk.find(b"\n")
            if first_nl != -1:
                seek_pos += first_nl + 1
                chunk = chunk[first_nl + 1 :]
        else:
            fh.seek(seek_pos)
            chunk = fh.read(MAX_READ_BYTES_PER_STOP)

    last_nl = chunk.rfind(b"\n")
    if last_nl != -1:
        complete_bytes = chunk[: last_nl + 1]
        remainder_bytes = chunk[last_nl + 1 :]
        safe_offset = seek_pos + last_nl + 1
    else:
        complete_bytes = b""
        remainder_bytes = chunk
        safe_offset = seek_pos

    def _try_collect(raw_bytes: bytes) -> None:
        nonlocal max_step
        line_str = raw_bytes.decode("utf-8", errors="replace").strip()
        if not line_str:
            return
        try:
            obj = json.loads(line_str)
        except json.JSONDecodeError:
            return
        if not isinstance(obj, dict):
            return
        step_idx = obj.get("step_index")
        if not isinstance(step_idx, int) or step_idx <= last_extracted_step:
            return
        steps.append(obj)
        if step_idx > max_step:
            max_step = step_idx

    if complete_bytes:
        for raw_line in complete_bytes.splitlines():
            _try_collect(raw_line)

    # Remainder without trailing '\n': only parse if already complete valid JSON,
    # and NEVER advance safe_offset past last_nl+1 so mid-flush lines are never lost.
    if remainder_bytes.strip():
        _try_collect(remainder_bytes)

    steps.sort(key=lambda item: int(item.get("step_index", -1)))
    return steps, max_step, safe_offset


def distill_steps_to_records(
    steps: List[Dict[str, Any]],
    workspace_root: Path,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Group incremental steps into turn digest records and compute summary deltas."""
    records: List[Dict[str, Any]] = []
    current_turn: Optional[Dict[str, Any]] = None
    pending_cmd_indices: List[int] = []

    delta_user_turns = 0
    delta_explicit_user_turns = 0
    delta_non_user_inputs = 0
    delta_tool_actions = 0
    touched_files_set = set()
    detected_dream_run = False

    def _flush_turn() -> None:
        nonlocal current_turn, pending_cmd_indices
        if current_turn is not None:
            compact: Dict[str, Any] = {
                "step_range": [current_turn["start_step"], current_turn["end_step"]],
                "timestamp": current_turn["timestamp"],
            }
            if current_turn["user_request"]:
                compact["user_request"] = current_turn["user_request"]
            if current_turn["files_modified"]:
                compact["files_modified"] = current_turn["files_modified"]
            if current_turn["commands"]:
                compact["commands"] = current_turn["commands"]
            if current_turn["assistant_conclusion"]:
                compact["assistant_conclusion"] = current_turn["assistant_conclusion"]
            if len(compact) > 2:
                records.append(compact)
        current_turn = None
        pending_cmd_indices = []

    for step in steps:
        step_idx = int(step.get("step_index", 0))
        step_type = str(step.get("type") or "")
        source = str(step.get("source") or "").upper()
        created_at = str(step.get("created_at") or format_iso_utc())

        if step_type == "USER_INPUT":
            _flush_turn()
            if source in _NON_USER_SOURCES:
                delta_non_user_inputs += 1
                continue

            user_text = extract_user_text(str(step.get("content") or ""))
            if _is_dream_signal(user_text):
                detected_dream_run = True
            if user_text:
                delta_user_turns += 1
                delta_explicit_user_turns += 1
            current_turn = {
                "start_step": step_idx,
                "end_step": step_idx,
                "timestamp": created_at,
                "user_request": user_text,
                "files_modified": [],
                "commands": [],
                "assistant_conclusion": "",
            }
            continue

        if current_turn is None:
            current_turn = {
                "start_step": step_idx,
                "end_step": step_idx,
                "timestamp": created_at,
                "user_request": "",
                "files_modified": [],
                "commands": [],
                "assistant_conclusion": "",
            }
        else:
            current_turn["end_step"] = step_idx

        if step_type == "PLANNER_RESPONSE":
            pending_cmd_indices = []
            tool_calls = step.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                for tc in tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tname = str(tc.get("name") or "")
                    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    if tname in _WRITE_TOOLS:
                        delta_tool_actions += 1
                        raw_path = decode_tool_arg(args.get("Path") or args.get("TargetFile") or args.get("path") or "")
                        if isinstance(raw_path, str) and raw_path:
                            if _is_dream_signal(raw_path):
                                detected_dream_run = True
                            norm = _normalize_rel_path(raw_path, workspace_root)
                            touched_files_set.add(norm)
                            if norm not in current_turn["files_modified"]:
                                current_turn["files_modified"].append(norm)
                    elif tname in _COMMAND_TOOLS:
                        delta_tool_actions += 1
                        raw_cmd = decode_tool_arg(args.get("CommandLine") or args.get("command") or "")
                        if isinstance(raw_cmd, str) and raw_cmd:
                            if _is_dream_signal(raw_cmd):
                                detected_dream_run = True
                            cmd_entry: Dict[str, Any] = {"cmd": _truncate_text(raw_cmd, MAX_CMD_CHARS)}
                            current_turn["commands"].append(cmd_entry)
                            pending_cmd_indices.append(len(current_turn["commands"]) - 1)
                    elif tname and not tname.startswith("update_"):
                        delta_tool_actions += 1

            content = str(step.get("content") or "").strip()
            if content:
                if _is_dream_signal(content):
                    detected_dream_run = True
                current_turn["assistant_conclusion"] = _truncate_text(content, MAX_CONCLUSION_CHARS)

        elif step_type == "GENERIC" and pending_cmd_indices:
            cmd_pos = pending_cmd_indices.pop(0)
            exit_code = step.get("exit_code")
            err_summary = _summarize_generic_error(step)
            if exit_code is not None:
                current_turn["commands"][cmd_pos]["exit_code"] = exit_code
            if err_summary:
                current_turn["commands"][cmd_pos]["error"] = err_summary

    _flush_turn()

    deltas = {
        "user_turns": delta_user_turns,
        "explicit_user_turns": delta_explicit_user_turns,
        "non_user_inputs": delta_non_user_inputs,
        "tool_actions": delta_tool_actions,
        "files_touched": sorted(touched_files_set),
        "is_dream_run": detected_dream_run,
    }
    return records, deltas


def _append_digest_bounded(digest_file: Path, records: List[Dict[str, Any]]) -> int:
    """Append JSONL records while enforcing MAX_DIGEST_BYTES_PER_CONV rolling cap."""
    new_lines = [json.dumps(rec, ensure_ascii=False) for rec in records]
    payload = "\n".join(new_lines) + "\n"
    payload_bytes = len(payload.encode("utf-8"))

    existing_bytes = digest_file.stat().st_size if digest_file.exists() else 0
    if existing_bytes + payload_bytes <= MAX_DIGEST_BYTES_PER_CONV:
        with digest_file.open("a", encoding="utf-8") as handle:
            handle.write(payload)
        return len(records)

    # Rolling compaction: keep newest records within MAX_DIGEST_BYTES_PER_CONV
    old_lines: List[str] = []
    if digest_file.exists():
        try:
            old_lines = [ln for ln in digest_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        except OSError:
            old_lines = []

    combined = old_lines + new_lines
    kept: List[str] = []
    running_bytes = 0
    for ln in reversed(combined):
        ln_bytes = len((ln + "\n").encode("utf-8"))
        if running_bytes + ln_bytes > MAX_DIGEST_BYTES_PER_CONV and kept:
            break
        kept.append(ln)
        running_bytes += ln_bytes
    kept.reverse()
    digest_file.write_text("\n".join(kept) + "\n", encoding="utf-8")
    return len(records)


def ingest_conversation_incremental(
    workspace_root: Path,
    conversation_id: str,
    transcript_path: Optional[Path],
    fallback_user_input: Optional[str] = None,
    now_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """Incrementally extract new steps for conversation_id and update ledger + digest file.

    Caller should hold FileLock on paths['lock_path'].
    """
    paths = ensure_dream_dirs(workspace_root)
    ledger = load_ledger(workspace_root)
    timestamp = now_iso or format_iso_utc()

    if not ledger.get("first_recorded_at"):
        ledger["first_recorded_at"] = timestamp

    convs = ledger.setdefault("conversations", {})
    entry = convs.get(conversation_id)
    if not isinstance(entry, dict):
        entry = {
            "first_seen_at": timestamp,
            "updated_at": timestamp,
            "last_extracted_step": -1,
            "last_byte_offset": 0,
            "consolidated_step": -1,
            "user_turns": 0,
            "explicit_user_turns": 0,
            "tool_actions": 0,
            "files_touched": [],
            "is_significant": False,
            "is_dream_run": False,
            "is_subagent": False,
        }

    last_step = int(entry.get("last_extracted_step", -1))
    last_offset = int(entry.get("last_byte_offset", 0))
    records: List[Dict[str, Any]] = []
    new_max_step = last_step

    if transcript_path is not None and transcript_path.exists():
        steps, new_max_step, new_offset = parse_new_transcript_steps(
            transcript_path, last_step, last_offset
        )
        entry["last_byte_offset"] = new_offset
        if steps:
            records, deltas = distill_steps_to_records(steps, workspace_root)
            entry["user_turns"] = int(entry.get("user_turns", 0)) + deltas["user_turns"]
            entry["explicit_user_turns"] = int(entry.get("explicit_user_turns", 0)) + deltas["explicit_user_turns"]
            entry["tool_actions"] = int(entry.get("tool_actions", 0)) + deltas["tool_actions"]
            merged_files = set(entry.get("files_touched") or []) | set(deltas["files_touched"])
            entry["files_touched"] = sorted(merged_files)[:100]
            if deltas["is_dream_run"]:
                entry["is_dream_run"] = True
            if int(entry.get("explicit_user_turns", 0)) == 0 and deltas["non_user_inputs"] > 0:
                entry["is_subagent"] = True
            elif int(entry.get("explicit_user_turns", 0)) > 0:
                entry["is_subagent"] = False
            entry["last_extracted_step"] = new_max_step
            entry["updated_at"] = timestamp
    elif fallback_user_input:
        cleaned = extract_user_text(fallback_user_input)
        if _is_dream_signal(cleaned):
            entry["is_dream_run"] = True
        if cleaned:
            next_synthetic_step = last_step + 1
            records = [
                {
                    "step_range": [next_synthetic_step, next_synthetic_step],
                    "timestamp": timestamp,
                    "user_request": cleaned,
                }
            ]
            entry["user_turns"] = int(entry.get("user_turns", 0)) + 1
            entry["explicit_user_turns"] = int(entry.get("explicit_user_turns", 0)) + 1
            entry["last_extracted_step"] = next_synthetic_step
            entry["updated_at"] = timestamp
            new_max_step = next_synthetic_step

    # Significance check: MUST have >=1 explicit user turn, NOT be a dream run or subagent,
    # and have either modified files, run tools, or >=2 interactive user turns.
    has_explicit_user = int(entry.get("explicit_user_turns", entry.get("user_turns", 0))) >= 1
    if entry.get("is_dream_run") or entry.get("is_subagent") or not has_explicit_user:
        entry["is_significant"] = False
    else:
        has_files = len(entry.get("files_touched") or []) > 0
        has_tools = int(entry.get("tool_actions", 0)) >= 1
        multi_turn = int(entry.get("user_turns", 0)) >= 2
        entry["is_significant"] = bool(has_files or has_tools or multi_turn)

    written = 0
    if records and not entry.get("is_dream_run") and not entry.get("is_subagent") and has_explicit_user:
        digest_file = paths["digests_dir"] / f"{conversation_id}.jsonl"
        written = _append_digest_bounded(digest_file, records)

    convs[conversation_id] = entry
    save_ledger(workspace_root, ledger)

    return {
        "records_written": written,
        "last_extracted_step": new_max_step,
        "last_byte_offset": int(entry.get("last_byte_offset", 0)),
        "is_significant": entry["is_significant"],
        "is_dream_run": entry["is_dream_run"],
        "is_subagent": entry.get("is_subagent", False),
    }
