#!/usr/bin/env python3
"""Stop lifecycle hook for antigravity-dream.

Reads Stop hook JSON from stdin, performs <40ms incremental transcript digesting
when a normal turn completes, and emits strict protojson output on stdout.
Always fails open so user turns are never disrupted.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dream_core import FileLock, get_dream_paths, resolve_workspace_root  # noqa: E402
from extract_turn import ingest_conversation_incremental  # noqa: E402


def handle_stop_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    default_out = {"decision": "stop"}

    if not isinstance(payload, dict):
        return default_out

    term_reason = str(payload.get("terminationReason") or "")
    fully_idle = payload.get("fullyIdle", True)
    cont_active = payload.get("continuationActive", False)

    if term_reason != "NO_TOOL_CALL" or not fully_idle or cont_active:
        return default_out

    conv_id = str(payload.get("conversationId") or "").strip()
    if not conv_id:
        return default_out

    ws_paths = payload.get("workspacePaths")
    if not isinstance(ws_paths, list):
        ws_paths = []
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None

    workspace_root = resolve_workspace_root(workspace_paths=ws_paths, cwd=cwd)
    if workspace_root is None:
        return default_out

    raw_tp = payload.get("transcriptPath")
    transcript_path = Path(raw_tp).expanduser() if isinstance(raw_tp, str) and raw_tp.strip() else None
    last_user_input = payload.get("lastUserInput") if isinstance(payload.get("lastUserInput"), str) else None

    paths = get_dream_paths(workspace_root)
    with FileLock(paths["lock_path"], timeout_sec=0.08):
        ingest_conversation_incremental(
            workspace_root=workspace_root,
            conversation_id=conv_id,
            transcript_path=transcript_path,
            fallback_user_input=last_user_input,
        )

    return default_out


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        result = handle_stop_payload(payload)
    except Exception:
        result = {"decision": "stop"}

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
