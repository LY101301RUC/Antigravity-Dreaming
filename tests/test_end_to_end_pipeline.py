import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "plugin"
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
DEPLOY_SCRIPT = REPO_ROOT / "scripts" / "deploy.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import dream_core  # noqa: E402


class TestEndToEndPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "thesis_workspace"
        (self.ws / ".git").mkdir(parents=True)
        (self.ws / "code").mkdir(parents=True)
        (self.ws / "code" / "run_iv.do").write_text("xtivreg2 tfp ...\n", encoding="utf-8")
        (self.ws / "paper").mkdir(parents=True)
        (self.ws / "paper" / "draft_v2.tex").write_text("\\section{Model}\n", encoding="utf-8")
        (self.ws / "AGENTS.md").write_text("# Handwritten Rules\n- Keep original data read-only.\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_cli(self, script_path: Path, args: list[str], stdin_data: str = None, cwd: Path = None) -> dict:
        proc = subprocess.run(
            [sys.executable, str(script_path)] + args,
            cwd=str(cwd or PLUGIN_DIR),
            input=stdin_data,
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertEqual(proc.stderr, "")
        return json.loads(proc.stdout.strip())

    def test_full_20_session_7_day_lifecycle_and_plugin_deploy(self) -> None:
        # 1. Verify deploy.py --dry-run passes 100% on real plugin bundle
        dry_res = self._run_cli(DEPLOY_SCRIPT, ["--dry-run"], cwd=REPO_ROOT)
        self.assertTrue(dry_res["ok"], msg=str(dry_res))
        self.assertIn("plugin.json", dry_res["files"])
        self.assertIn("hooks.json", dry_res["files"])
        self.assertIn("skills/dream/SKILL.md", dry_res["files"])

        # Also test actual deploy into an isolated temp target directory
        temp_install_target = Path(self._tmp.name) / "installed_plugins" / "antigravity-dream"
        install_res = self._run_cli(DEPLOY_SCRIPT, ["--target", str(temp_install_target)], cwd=REPO_ROOT)
        self.assertTrue(install_res["ok"])
        self.assertTrue((temp_install_target / "hooks.json").exists())

        # 2. Simulate 20 real conversations via Stop hook + 1 trivial greeting
        tx_dir = Path(self._tmp.name) / "transcripts"
        tx_dir.mkdir()
        for idx in range(20):
            tp = tx_dir / f"conv_{idx:02d}.jsonl"
            req_text = (
                "先用旧脚本 code/legacy_ols.do 跑基准"
                if idx == 0
                else f"第 {idx} 轮：改用 `code/run_iv.do` 安装量工具变量，更新 `paper/draft_v2.tex`"
            )
            tp.write_text(
                json.dumps(
                    {
                        "step_index": 0,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-10T08:00:00Z",
                        "content": f"<USER_REQUEST>{req_text}</USER_REQUEST>",
                    },
                    ensure_ascii=False,
                )
                + "\n"
                + json.dumps(
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-10T08:01:00Z",
                        "tool_calls": [
                            {"name": "edit_file", "args": {"Path": json.dumps(str(self.ws / "code" / "run_iv.do"))}}
                        ],
                        "content": "已完成 IV 回归设定更新。",
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            stop_out = self._run_cli(
                temp_install_target / "scripts" / "hook_stop.py",
                [],
                stdin_data=json.dumps(
                    {
                        "conversationId": f"conv-{idx:02d}",
                        "workspacePaths": [str(self.ws)],
                        "transcriptPath": str(tp),
                        "terminationReason": "NO_TOOL_CALL",
                        "fullyIdle": True,
                        "continuationActive": False,
                    }
                ),
                cwd=temp_install_target,
            )
            self.assertEqual(stop_out, {"decision": "stop"})

        # Backdate first_seen_at by 8 days so >=20 convs AND >=168h gate triggers
        old_iso = dream_core.format_iso_utc(datetime.now(timezone.utc) - timedelta(days=8))
        ledger = dream_core.load_ledger(self.ws)
        ledger["first_recorded_at"] = old_iso
        ledger["conversations"]["conv-00"]["first_seen_at"] = old_iso
        dream_core.save_ledger(self.ws, ledger)

        # 3. SessionStart hook fires zero-token reminder on session 21
        ss_out = self._run_cli(
            temp_install_target / "scripts" / "hook_session_start.py",
            [],
            stdin_data=json.dumps({"conversationId": "conv-21", "workspacePaths": [str(self.ws)]}),
            cwd=temp_install_target,
        )
        self.assertIn("injectSteps", ss_out)
        self.assertEqual(ss_out["injectSteps"][0]["systemMessage"]["systemMessage"], "")
        self.assertIn("20", ss_out["injectSteps"][0]["systemMessage"]["metadata"]["user_markdown"])

        # 4. Run prepare_dream.py CLI
        staging_base = Path(self._tmp.name) / "scratch_staging"
        prep_out = self._run_cli(
            temp_install_target / "scripts" / "prepare_dream.py",
            ["--workspace", str(self.ws), "--staging-base", str(staging_base)],
            cwd=temp_install_target,
        )
        self.assertTrue(prep_out["action_needed"])
        self.assertEqual(prep_out["unconsolidated_session_count"], 20)

        # 5. Stage consolidated four-tier rules (resolving conv_00 dead path -> live code/run_iv.do)
        cdir = Path(prep_out["candidates_dir"])
        (cdir / "dream-index.md").write_text(
            "---\n"
            "trigger: always_on\n"
            "description: Project baseline and active empirical entrypoints\n"
            "---\n"
            "# Project Memory Index\n"
            "- **2026-12-10**: Active IV estimation script is `code/run_iv.do` (superseded legacy OLS); manuscript draft is `paper/draft_v2.tex`.\n"
            "- Scoped rules: `dream-glob-stata.md` (`*.do`), `dream-topic-iv-spec.md` (IV specification details).\n",
            encoding="utf-8",
        )
        (cdir / "dream-glob-stata.md").write_text(
            "---\n"
            "trigger: glob\n"
            "globs: \"*.do\"\n"
            "description: Stata regression conventions and installation-flow measure rules\n"
            "---\n"
            "- Always run IV specs via `code/run_iv.do` using installation-flow exposure.\n",
            encoding="utf-8",
        )
        (cdir / "dream-topic-iv-spec.md").write_text(
            "---\n"
            "trigger: model_decision\n"
            "description: Instrumental variable construction and two-stage least squares identification notes\n"
            "---\n"
            "- **2026-12-10**: Main specification uses `xtivreg2` with city-clustered SEs.\n",
            encoding="utf-8",
        )

        # 6. Lint via CLI
        lint_out = self._run_cli(
            temp_install_target / "scripts" / "dream_lint.py",
            ["--staging-dir", prep_out["staging_dir"]],
            cwd=temp_install_target,
        )
        self.assertTrue(lint_out["ok"])
        self.assertEqual(len(lint_out["diff_summary"]["added"]), 3)

        # 7. Atomic Commit via CLI
        commit_out = self._run_cli(
            temp_install_target / "scripts" / "commit_dream.py",
            ["--staging-dir", prep_out["staging_dir"]],
            cwd=temp_install_target,
        )
        self.assertTrue(commit_out["ok"])
        self.assertEqual(commit_out["conversations_advanced"], 20)

        # 8. Post-commit SessionStart hook must now be completely silent ({})
        ss_after = self._run_cli(
            temp_install_target / "scripts" / "hook_session_start.py",
            [],
            stdin_data=json.dumps({"conversationId": "conv-22", "workspacePaths": [str(self.ws)]}),
            cwd=temp_install_target,
        )
        self.assertEqual(ss_after, {})

        # 9. Status-only CLI reports 0 pending conversations and 3 active rules
        status_out = self._run_cli(
            temp_install_target / "scripts" / "prepare_dream.py",
            ["--workspace", str(self.ws), "--status-only"],
            cwd=temp_install_target,
        )
        self.assertEqual(status_out["gate"]["pending_conversations"], 0)
        self.assertEqual(len(status_out["active_dream_rules"]), 3)
        self.assertEqual(len(status_out["available_snapshots"]), 1)

        # 10. Rollback CLI cleanly restores empty pre-dream state and resets cursors back to 20 pending
        rb_out = self._run_cli(
            temp_install_target / "scripts" / "commit_dream.py",
            ["--workspace", str(self.ws), "--rollback", "latest"],
            cwd=temp_install_target,
        )
        self.assertTrue(rb_out["ok"])
        status_rb = self._run_cli(
            temp_install_target / "scripts" / "prepare_dream.py",
            ["--workspace", str(self.ws), "--status-only"],
            cwd=temp_install_target,
        )
        self.assertEqual(status_rb["gate"]["pending_conversations"], 20)
        self.assertEqual(len(status_rb["active_dream_rules"]), 0)


if __name__ == "__main__":
    unittest.main()
