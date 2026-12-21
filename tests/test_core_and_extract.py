import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "plugin" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import dream_core  # noqa: E402
import extract_turn  # noqa: E402


class TestCoreAndExtract(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "sample_repo"
        self.ws.mkdir(parents=True)
        (self.ws / ".git").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_ephemeral_brain_path_rejected_without_workspace(self) -> None:
        brain_scratch = Path("/Users/example/.gemini/antigravity/brain/00000000-0000-0000-0000-000000000000/scratch")
        self.assertTrue(dream_core.is_ephemeral_brain_path(brain_scratch))
        resolved = dream_core.resolve_workspace_root(
            workspace_paths=[],
            cwd=str(brain_scratch),
            allow_global_fallback=False,
        )
        self.assertIsNone(resolved)

    def test_workspace_uri_and_subdir_resolution(self) -> None:
        sub = self.ws / "src" / "models"
        sub.mkdir(parents=True)
        resolved_uri = dream_core.resolve_workspace_root(workspace_paths=[f"file://{self.ws}"])
        self.assertEqual(resolved_uri, self.ws.resolve())
        resolved_cwd = dream_core.resolve_workspace_root(workspace_paths=[], cwd=str(sub))
        self.assertEqual(resolved_cwd, self.ws.resolve())

    def test_secret_redaction(self) -> None:
        raw = (
            "key1=sk-ant-api03-abcdefghijklmnopqrstuvwxyz123456 "
            "key2=sk-proj-abcdefghijklmnopqrstuvwxyz123456 "
            "gkey=AIzaSyDaGmWKa4JsXZ-fakegooglekey123456789 "
            "Authorization: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9 "
            "password = 'superSecretPassword12345'"
        )
        cleaned = dream_core.redact_secrets(raw)
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", cleaned)
        self.assertNotIn("AIzaSyDaGm", cleaned)
        self.assertNotIn("eyJhbGci", cleaned)
        self.assertNotIn("superSecretPassword12345", cleaned)
        self.assertIn("[REDACTED_", cleaned)

    def test_incremental_transcript_extraction_and_double_encoded_args(self) -> None:
        transcript = Path(self._tmp.name) / "transcript.jsonl"
        target_file = self.ws / "analysis" / "reg.do"
        lines = [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-20T10:00:00Z",
                "content": (
                    "<USER_REQUEST>\n核心解释变量改用安装量口径 L1rob_exposure，保留4位小数\n</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>\nThe current local time is: 2026-12-20T18:00:00+08:00.\n</ADDITIONAL_METADATA>"
                ),
            },
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T10:00:03Z",
                "tool_calls": [
                    {
                        "name": "write_file",
                        "args": {"Path": json.dumps(str(target_file)), "Content": json.dumps("xtreg y x, fe")},
                    },
                    {
                        "name": "run_command",
                        "args": {"CommandLine": json.dumps("pytest -q --api-key=sk-abcdefghijklmnopqrstuvwxyz1234")},
                    },
                ],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "GENERIC",
                "status": "ERROR",
                "exit_code": 1,
                "error": "AssertionError: decimals != 4",
                "created_at": "2026-12-20T10:00:05Z",
                "content": "failed",
            },
            {
                "step_index": 3,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T10:00:09Z",
                "content": "已修正为安装量口径并统一保留 4 位小数。",
            },
        ]
        transcript.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n", encoding="utf-8")

        t0 = time.monotonic()
        res1 = extract_turn.ingest_conversation_incremental(
            workspace_root=self.ws,
            conversation_id="conv-001",
            transcript_path=transcript,
            now_iso="2026-12-20T10:00:10Z",
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertLess(elapsed_ms, 100.0)
        self.assertEqual(res1["records_written"], 1)
        self.assertEqual(res1["last_extracted_step"], 3)
        self.assertTrue(res1["is_significant"])

        # Verify .gitignore auto-created
        gitignore = self.ws / ".agents" / "dream" / ".gitignore"
        self.assertEqual(gitignore.read_text(encoding="utf-8"), "*\n")

        # Verify idempotency when no new steps exist
        res2 = extract_turn.ingest_conversation_incremental(
            workspace_root=self.ws,
            conversation_id="conv-001",
            transcript_path=transcript,
            now_iso="2026-12-20T10:01:00Z",
        )
        self.assertEqual(res2["records_written"], 0)

        # Append a second turn and ensure only delta is written
        turn2 = [
            {
                "step_index": 4,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-20T10:05:00Z",
                "content": "<USER_REQUEST>再检查一下聚类标准误</USER_REQUEST>",
            },
            {
                "step_index": 5,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-20T10:05:04Z",
                "content": "标准误已按城市 id 聚类。",
            },
        ]
        with transcript.open("a", encoding="utf-8") as fh:
            for item in turn2:
                fh.write(json.dumps(item, ensure_ascii=False) + "\n")

        res3 = extract_turn.ingest_conversation_incremental(
            workspace_root=self.ws,
            conversation_id="conv-001",
            transcript_path=transcript,
            now_iso="2026-12-20T10:05:05Z",
        )
        self.assertEqual(res3["records_written"], 1)
        self.assertEqual(res3["last_extracted_step"], 5)

        digest_path = self.ws / ".agents" / "dream" / "digests" / "conv-001.jsonl"
        records = [json.loads(ln) for ln in digest_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["files_modified"], ["analysis/reg.do"])
        self.assertNotIn("ADDITIONAL_METADATA", records[0]["user_request"])
        self.assertIn("[REDACTED_API_KEY]", records[0]["commands"][0]["cmd"])
        self.assertEqual(records[0]["commands"][0]["exit_code"], 1)
        self.assertIn("decimals != 4", records[0]["commands"][0]["error"])

    def test_trivial_chat_and_dream_run_filtering(self) -> None:
        t_trivial = Path(self._tmp.name) / "trivial.jsonl"
        t_trivial.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>你好</USER_REQUEST>"})
            + "\n"
            + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "你好！"})
            + "\n",
            encoding="utf-8",
        )
        res_triv = extract_turn.ingest_conversation_incremental(self.ws, "conv-triv", t_trivial)
        self.assertFalse(res_triv["is_significant"])

        t_dream = Path(self._tmp.name) / "dream.jsonl"
        t_dream.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>运行 dream</USER_REQUEST>"})
            + "\n"
            + json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": "\"python3 prepare_dream.py\""}}],
                }
            )
            + "\n",
            encoding="utf-8",
        )
        res_dream = extract_turn.ingest_conversation_incremental(self.ws, "conv-dream", t_dream)
        self.assertTrue(res_dream["is_dream_run"])
        self.assertFalse(res_dream["is_significant"])
        self.assertEqual(res_dream["records_written"], 0)

    def test_dual_threshold_20_convs_168_hours_and_40_force_cap(self) -> None:
        base_dt = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
        ledger = dream_core.new_empty_ledger(self.ws)
        ledger["first_recorded_at"] = dream_core.format_iso_utc(base_dt)

        for idx in range(20):
            ledger["conversations"][f"c-{idx}"] = {
                "first_seen_at": dream_core.format_iso_utc(base_dt + timedelta(hours=idx)),
                "updated_at": dream_core.format_iso_utc(base_dt + timedelta(hours=idx + 1)),
                "last_extracted_step": 5,
                "consolidated_step": -1,
                "is_significant": True,
                "is_dream_run": False,
            }

        # 20 conversations, but only 72 hours elapsed (< 168h) -> NOT due
        gate_early = dream_core.evaluate_dream_gate(ledger, now_utc=base_dt + timedelta(hours=72))
        self.assertFalse(gate_early["due"])
        self.assertEqual(gate_early["pending_conversations"], 20)

        # 20 conversations AND 169 hours elapsed (>= 168h) -> DUE
        gate_due = dream_core.evaluate_dream_gate(ledger, now_utc=base_dt + timedelta(hours=169))
        self.assertTrue(gate_due["due"])
        self.assertEqual(gate_due["reason"], "dual_threshold_met")

        # 40 conversations in just 48 hours -> DUE via force cap
        for idx in range(20, 40):
            ledger["conversations"][f"c-{idx}"] = {
                "first_seen_at": dream_core.format_iso_utc(base_dt + timedelta(hours=10)),
                "updated_at": dream_core.format_iso_utc(base_dt + timedelta(hours=11)),
                "last_extracted_step": 3,
                "consolidated_step": -1,
                "is_significant": True,
                "is_dream_run": False,
            }
        gate_force = dream_core.evaluate_dream_gate(ledger, now_utc=base_dt + timedelta(hours=48))
        self.assertTrue(gate_force["due"])
        self.assertEqual(gate_force["reason"], "force_conversation_cap")


if __name__ == "__main__":
    unittest.main()
