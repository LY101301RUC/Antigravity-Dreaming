import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "plugin" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import commit_dream  # noqa: E402
import dream_core  # noqa: E402
import dream_lint  # noqa: E402
import extract_turn  # noqa: E402
import prepare_dream  # noqa: E402


class TestPrepareLintAndCommit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "econ_project"
        (self.ws / ".git").mkdir(parents=True)
        (self.ws / "src").mkdir(parents=True)
        (self.ws / "src" / "clean_panel.py").write_text("print('ok')\n", encoding="utf-8")
        (self.ws / "AGENTS.md").write_text("# User Handwritten Root Rules\n- Keep tables 4 decimals.\n", encoding="utf-8")
        # User custom rule inside .agents/rules/ that Dream must NEVER touch
        user_rule_dir = self.ws / ".agents" / "rules"
        user_rule_dir.mkdir(parents=True)
        (user_rule_dir / "custom-user-rule.md").write_text(
            "---\ntrigger: always_on\ndescription: User rule\n---\nKeep safe.\n",
            encoding="utf-8",
        )
        # Pre-existing old dream rule that should be backed up and pruned if omitted
        (user_rule_dir / "dream-topic-legacy.md").write_text(
            "---\ntrigger: model_decision\ndescription: Legacy exploratory mechanism notes\n---\nOld content.\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_pending_session(self, conv_id: str, max_step: int = 3) -> Path:
        tp = Path(self._tmp.name) / f"{conv_id}.jsonl"
        steps = [
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "created_at": "2026-12-18T09:00:00Z",
                "content": "<USER_REQUEST>把清洗脚本迁移到 src/clean_panel.py</USER_REQUEST>",
            },
            {
                "step_index": max_step,
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-18T09:01:00Z",
                "tool_calls": [
                    {"name": "write_file", "args": {"Path": json.dumps(str(self.ws / "src" / "clean_panel.py"))}}
                ],
                "content": "已完成迁移。",
            },
        ]
        tp.write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in steps) + "\n", encoding="utf-8")
        extract_turn.ingest_conversation_incremental(self.ws, conv_id, tp, now_iso="2026-12-18T09:01:05Z")
        return tp

    def test_lint_catches_all_six_violation_classes_and_allows_math_ratios(self) -> None:
        cdir = Path(self._tmp.name) / "candidates_bad"
        cdir.mkdir()

        # 1. Illegal protected filename inside candidates/
        (cdir / "AGENTS.md").write_text("illegal overwrite", encoding="utf-8")

        # 2. Missing globs on dream-glob-*
        (cdir / "dream-glob-stata.md").write_text(
            "---\ntrigger: glob\ndescription: Stata rules\n---\nBody.\n",
            encoding="utf-8",
        )

        # 3. Relative date + dead path + secret + >120 lines on dream-index.md
        filler = "\n".join(f"- Item {i}" for i in range(125))
        (cdir / "dream-index.md").write_text(
            "---\n"
            "trigger: always_on\n"
            "description: Project active memory index\n"
            "---\n"
            "- 昨天我们修改了 `src/deleted_old.py` 并测试了 `VA/H` 与 `TFPCH/TECH` 比值。\n"
            "- Leaked key: sk-proj-abcdefghijklmnopqrstuvwxyz123456\n"
            f"{filler}\n",
            encoding="utf-8",
        )

        res = dream_lint.lint_candidates(cdir, self.ws)
        self.assertFalse(res["ok"])
        checks_hit = {e["check"] for e in res["errors"]}
        self.assertIn("namespace", checks_hit)
        self.assertIn("frontmatter", checks_hit)
        self.assertIn("budget", checks_hit)
        self.assertIn("relative_date", checks_hit)
        self.assertIn("dead_path", checks_hit)
        self.assertIn("secrets", checks_hit)

        # Ensure VA/H and TFPCH/TECH did NOT trigger false-positive dead_path errors
        dead_msgs = [e["message"] for e in res["errors"] if e["check"] == "dead_path"]
        self.assertEqual(len(dead_msgs), 1)
        self.assertIn("src/deleted_old.py", dead_msgs[0])

    def test_prepare_commit_concurrent_cursor_safety_and_rollback(self) -> None:
        tp = self._seed_pending_session("conv-alpha", max_step=3)
        staging_base = Path(self._tmp.name) / "staging"

        prep = prepare_dream.build_dream_bundle(self.ws, staging_base)
        self.assertTrue(prep["action_needed"])
        self.assertEqual(prep["unconsolidated_session_count"], 1)

        bundle = json.loads(Path(prep["bundle_path"]).read_text(encoding="utf-8"))
        self.assertEqual(bundle["target_cursors"]["conv-alpha"], 3)
        self.assertIn("src/clean_panel.py", bundle["workspace_tree_snapshot"]["files"])
        self.assertIn("workspace/AGENTS.md", bundle["handwritten_rules_readonly_do_not_duplicate"])

        # Simulate concurrent new turn arriving on conv-alpha (step 7) BEFORE commit runs!
        with tp.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "step_index": 6,
                        "type": "USER_INPUT",
                        "created_at": "2026-12-20T11:00:00Z",
                        "content": "<USER_REQUEST>补充稳健性检验</USER_REQUEST>",
                    },
                    ensure_ascii=False,
                )
                + "\n"
                + json.dumps(
                    {
                        "step_index": 7,
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-20T11:00:05Z",
                        "content": "已补充。",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
        extract_turn.ingest_conversation_incremental(self.ws, "conv-alpha", tp, now_iso="2026-12-20T11:00:06Z")

        # Write valid candidate dream-*.md files (omitting dream-topic-legacy.md so it gets pruned)
        cdir = Path(prep["candidates_dir"])
        (cdir / "dream-index.md").write_text(
            "---\n"
            "trigger: always_on\n"
            "description: Active baseline and key architecture index\n"
            "---\n"
            "# Project Memory Index\n"
            "- **2026-12-18**: Panel cleaning entrypoint is `src/clean_panel.py`; decomposition ratio `VA/H` verified.\n",
            encoding="utf-8",
        )
        (cdir / "dream-glob-python.md").write_text(
            "---\n"
            "trigger: glob\n"
            "globs: \"*.py\"\n"
            "description: Python data cleaning script conventions\n"
            "---\n"
            "- Keep `src/clean_panel.py` compatible with Python 3.9+.\n",
            encoding="utf-8",
        )
        (cdir / "dream-topic-malmquist.md").write_text(
            "---\n"
            "trigger: model_decision\n"
            "description: >- \n"
            "  DEA-Malmquist variable definitions and TECH vs TECCH label rules.\n"
            "---\n"
            "- Verify Stata variable labels before interpreting `TECH` and `TECCH`.\n",
            encoding="utf-8",
        )

        lint_ok = dream_lint.lint_candidates(cdir, self.ws)
        self.assertTrue(lint_ok["ok"], msg=str(lint_ok["errors"]))
        self.assertEqual(lint_ok["diff_summary"]["removed"], ["dream-topic-legacy.md"])

        commit_res = commit_dream.commit_staged_dream(Path(prep["staging_dir"]))
        self.assertTrue(commit_res["ok"])
        self.assertEqual(commit_res["removed_files"], ["dream-topic-legacy.md"])

        rules_dir = self.ws / ".agents" / "rules"
        self.assertTrue((rules_dir / "dream-index.md").exists())
        self.assertTrue((rules_dir / "dream-glob-python.md").exists())
        self.assertTrue((rules_dir / "dream-topic-malmquist.md").exists())
        self.assertFalse((rules_dir / "dream-topic-legacy.md").exists())
        # Handwritten custom rule MUST remain untouched
        self.assertTrue((rules_dir / "custom-user-rule.md").exists())

        # Check concurrent cursor safety: consolidated_step advanced to 3, while last_extracted_step is 7!
        ledger_after = dream_core.load_ledger(self.ws)
        self.assertEqual(ledger_after["conversations"]["conv-alpha"]["consolidated_step"], 3)
        self.assertEqual(ledger_after["conversations"]["conv-alpha"]["last_extracted_step"], 7)
        # Therefore conv-alpha is STILL pending for steps 6..7!
        self.assertEqual(dream_core.list_pending_conversations(ledger_after), ["conv-alpha"])

        # Rollback restores legacy rule, removes new dream-* rules, keeps custom rule, and restores cursor -1
        rb = commit_dream.rollback_dream(self.ws, snapshot_id="latest")
        self.assertTrue(rb["ok"])
        self.assertTrue((rules_dir / "dream-topic-legacy.md").exists())
        self.assertFalse((rules_dir / "dream-index.md").exists())
        self.assertTrue((rules_dir / "custom-user-rule.md").exists())
        ledger_rb = dream_core.load_ledger(self.ws)
        self.assertEqual(ledger_rb["conversations"]["conv-alpha"]["consolidated_step"], -1)


if __name__ == "__main__":
    unittest.main()
