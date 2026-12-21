#!/usr/bin/env python3
"""SessionStart lifecycle hook for antigravity-dream.

Checks workspace dream thresholds (default: >=20 significant conversations and >=7 days,
or >=40 significant conversations) with 24-hour reminder cooldown in <20ms and 0 LLM calls.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dream_core import (  # noqa: E402
    FileLock,
    evaluate_dream_gate,
    format_iso_utc,
    get_dream_paths,
    load_ledger,
    resolve_workspace_root,
    save_ledger,
    utc_now,
)


def handle_session_start_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        return {}

    conv_id = str(payload.get("conversationId") or "").strip()
    ws_paths = payload.get("workspacePaths")
    if not isinstance(ws_paths, list):
        ws_paths = []
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None

    workspace_root = resolve_workspace_root(workspace_paths=ws_paths, cwd=cwd)
    if workspace_root is None:
        return {}

    paths = get_dream_paths(workspace_root)
    if not paths["ledger_path"].exists():
        return {}

    now = utc_now()
    ledger = load_ledger(workspace_root)
    notified = ledger.get("notified_conversations") or []
    if conv_id and conv_id in notified:
        return {}

    gate = evaluate_dream_gate(ledger, now_utc=now)
    if not gate["should_notify"]:
        return {}

    with FileLock(paths["lock_path"], timeout_sec=0.08):
        fresh_ledger = load_ledger(workspace_root)
        fresh_notified = fresh_ledger.setdefault("notified_conversations", [])
        if conv_id and conv_id in fresh_notified:
            return {}
        fresh_gate = evaluate_dream_gate(fresh_ledger, now_utc=now)
        if not fresh_gate["should_notify"]:
            return {}
        if conv_id:
            fresh_notified.append(conv_id)
        fresh_ledger["last_notified_at"] = format_iso_utc(now)
        fresh_ledger["last_notified_reason"] = fresh_gate["reason"]
        save_ledger(workspace_root, fresh_ledger)
        gate = fresh_gate

    days = round(gate["elapsed_hours"] / 24.0, 1)
    pending = gate["pending_conversations"]
    notice_md = (
        f"💤 **Antigravity Dream**：当前工作区已累计 **{pending}** 次未整理有效会话"
        f"（距上次记忆整理约 **{days}** 天）。闲时可切换至 **Gemini Helium** 输入「运行 dream」整理项目记忆。"
    )

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": "",
                    "metadata": {
                        "user_markdown": notice_md,
                    },
                }
            }
        ]
    }


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        result = handle_session_start_payload(payload)
    except Exception:
        result = {}

    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
