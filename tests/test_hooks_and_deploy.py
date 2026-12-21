import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugin"
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import deploy  # noqa: E402
import dream_core  # noqa: E402
import extract_turn  # noqa: E402


class TestLifecycleHooksAndDeploy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "proj"
        self.ws.mkdir(parents=True)
        (self.ws / ".git").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_hook(self, script_name: str, payload_raw: str, env_extra: dict = None) -> tuple[dict, float]:
        env = os.environ.copy()
        if env_extra:
            env.update(env_extra)
        t0 = time.monotonic()
        proc = subprocess.run(
            [sys.executable, f"./scripts/{script_name}"],
            cwd=str(PLUGIN_DIR),
            input=payload_raw,
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        self.assertEqual(proc.stderr, "")
        parsed = json.loads(proc.stdout.strip())
        return parsed, elapsed_ms

    def test_stop_hook_protojson_and_gating(self) -> None:
        transcript = Path(self._tmp.name) / "t1.jsonl"
        transcript.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "type": "USER_INPUT",
                    "created_at": "2026-12-20T12:00:00Z",
                    "content": "<USER_REQUEST>更新配置文件</USER_REQUEST>",
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "step_index": 1,
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-20T12:00:02Z",
                    "tool_calls": [{"name": "write_file", "args": {"Path": json.dumps(str(self.ws / "cfg.json"))}}],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

        # Should ignore when continuationActive is True
        ignored_out, _ = self._run_hook(
            "hook_stop.py",
            json.dumps(
                {
                    "conversationId": "c1",
                    "workspacePaths": [str(self.ws)],
                    "transcriptPath": str(transcript),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": True,
                }
            ),
        )
        self.assertEqual(ignored_out, {"decision": "stop"})
        self.assertFalse((self.ws / ".agents" / "dream" / "ledger.json").exists())

        # Normal completion records digest and outputs strict Stop protojson
        out, ms = self._run_hook(
            "hook_stop.py",
            json.dumps(
                {
                    "conversationId": "c1",
                    "workspacePaths": [str(self.ws)],
                    "transcriptPath": str(transcript),
                    "terminationReason": "NO_TOOL_CALL",
                    "fullyIdle": True,
                    "continuationActive": False,
                }
            ),
        )
        self.assertEqual(out, {"decision": "stop"})
        self.assertLess(ms, 250.0)  # full Python subprocess startup + parse
        ledger = dream_core.load_ledger(self.ws)
        self.assertIn("c1", ledger["conversations"])
        self.assertTrue(ledger["conversations"]["c1"]["is_significant"])

        # Malformed JSON fails open cleanly
        bad_out, _ = self._run_hook("hook_stop.py", "{not-valid-json")
        self.assertEqual(bad_out, {"decision": "stop"})

    def test_session_start_hook_zero_token_notice_and_idempotency(self) -> None:
        base_dt = datetime.now(timezone.utc) - timedelta(days=8)
        ledger = dream_core.new_empty_ledger(self.ws)
        ledger["first_recorded_at"] = dream_core.format_iso_utc(base_dt)
        for i in range(20):
            ledger["conversations"][f"old-{i}"] = {
                "first_seen_at": dream_core.format_iso_utc(base_dt + timedelta(hours=i)),
                "updated_at": dream_core.format_iso_utc(base_dt + timedelta(hours=i + 1)),
                "last_extracted_step": 4,
                "consolidated_step": -1,
                "is_significant": True,
                "is_dream_run": False,
            }
        dream_core.save_ledger(self.ws, ledger)

        payload = json.dumps({"conversationId": "new-session-1", "workspacePaths": [str(self.ws)]})
        out1, _ = self._run_hook("hook_session_start.py", payload)
        # Verify strict protojson shape: injectSteps -> systemMessage -> {systemMessage: "", metadata: {user_markdown: ...}}
        self.assertEqual(list(out1.keys()), ["injectSteps"])
        step = out1["injectSteps"][0]["systemMessage"]
        self.assertEqual(step["systemMessage"], "")  # 0 tokens sent to LLM
        self.assertIn("20", step["metadata"]["user_markdown"])
        self.assertIn("Gemini Helium", step["metadata"]["user_markdown"])

        # Second firing on same conversationId must return empty {}
        out2, _ = self._run_hook("hook_session_start.py", payload)
        self.assertEqual(out2, {})

    def test_antigravity_transcript_fixture_compatibility(self) -> None:
        fixture_tp = REPO_ROOT / "tests" / "fixtures" / "sample_antigravity_transcript.jsonl"
        self.assertTrue(fixture_tp.exists())
        t0 = time.monotonic()
        steps, max_idx, safe_offset = extract_turn.parse_new_transcript_steps(fixture_tp, -1)
        records, deltas = extract_turn.distill_steps_to_records(steps, Path("/tmp/example_repo"))
        parse_ms = (time.monotonic() - t0) * 1000.0
        self.assertEqual(max_idx, 9)
        self.assertEqual(safe_offset, fixture_tp.stat().st_size)
        self.assertEqual(len(records), 2)
        self.assertEqual(deltas["user_turns"], 2)
        self.assertIn("src/run_panel.py", deltas["files_touched"])
        self.assertEqual(records[1]["commands"][0]["exit_code"], 1)
        self.assertIn("cluster column missing", records[1]["commands"][0]["error"])
        self.assertLess(parse_ms, 50.0)

    def test_deploy_validator_catches_invalid_plugin_keys(self) -> None:
        bad_dir = Path(self._tmp.name) / "bad_plugin"
        bad_dir.mkdir()
        (bad_dir / "plugin.json").write_text(
            json.dumps({"name": "bad", "illegalCustomKey": 123}),
            encoding="utf-8",
        )
        (bad_dir / "hooks.json").write_text(
            json.dumps({"bad": {"Stop": [{"type": "command", "command": "echo {}", "timeout": 10000}]}}),
            encoding="utf-8",
        )
        errs = deploy.validate_plugin_bundle(bad_dir)
        joined = "\n".join(errs)
        self.assertIn("illegalCustomKey", joined)
        self.assertIn("timeout", joined)
        self.assertIn("SKILL.md", joined)


if __name__ == "__main__":
    unittest.main()
