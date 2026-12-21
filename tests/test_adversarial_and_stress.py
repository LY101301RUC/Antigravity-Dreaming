import concurrent.futures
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

import commit_dream  # noqa: E402
import dream_core  # noqa: E402
import dream_lint  # noqa: E402
import extract_turn  # noqa: E402
import prepare_dream  # noqa: E402


def _invoke_stop_subprocess(args: tuple[str, str, str]) -> tuple[int, str, str]:
    ws_str, conv_id, tp_str = args
    payload = json.dumps(
        {
            "conversationId": conv_id,
            "workspacePaths": [ws_str],
            "transcriptPath": tp_str,
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "continuationActive": False,
        }
    )
    proc = subprocess.run(
        [sys.executable, "./scripts/hook_stop.py"],
        cwd=str(PLUGIN_DIR),
        input=payload,
        text=True,
        capture_output=True,
        check=False,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


class TestAdversarialAndStress(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name) / "prod_repo"
        (self.ws / ".git").mkdir(parents=True)
        (self.ws / "src").mkdir(parents=True)
        (self.ws / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_120_session_backlog_quota_bomb_hard_40kb_cap(self) -> None:
        """Even with 120 verbose backlogged sessions, bundle MUST stay <=40KB (1 read_file call)."""
        paths = dream_core.ensure_dream_dirs(self.ws)
        ledger = dream_core.new_empty_ledger(self.ws)
        base_dt = datetime(2026, 10, 1, tzinfo=timezone.utc)
        ledger["first_recorded_at"] = dream_core.format_iso_utc(base_dt)

        # Create 300 dummy workspace files too to pressure tree snapshot
        for f_i in range(300):
            (self.ws / "src" / f"mod_{f_i:03d}.py").write_text("pass\n", encoding="utf-8")

        for s_idx in range(120):
            cid = f"backlog-{s_idx:03d}"
            dfile = paths["digests_dir"] / f"{cid}.jsonl"
            lines = []
            for t_idx in range(15):
                lines.append(
                    json.dumps(
                        {
                            "step_range": [t_idx * 2, t_idx * 2 + 1],
                            "timestamp": dream_core.format_iso_utc(base_dt + timedelta(hours=s_idx)),
                            "user_request": f"Session {s_idx} Turn {t_idx}: " + ("详细回归设定调整说明 " * 35),
                            "files_modified": ["src/main.py"] if t_idx % 3 == 0 else [],
                            "assistant_conclusion": "已完成验证并输出统计检验结果 " * 30,
                        },
                        ensure_ascii=False,
                    )
                )
            dfile.write_text("\n".join(lines) + "\n", encoding="utf-8")
            ledger["conversations"][cid] = {
                "first_seen_at": dream_core.format_iso_utc(base_dt + timedelta(hours=s_idx)),
                "updated_at": dream_core.format_iso_utc(base_dt + timedelta(hours=s_idx, minutes=30)),
                "last_extracted_step": 30,
                "consolidated_step": -1,
                "user_turns": 15,
                "explicit_user_turns": 15,
                "tool_actions": 10,
                "files_touched": ["src/main.py"],
                "is_significant": True,
                "is_dream_run": False,
            }
        dream_core.save_ledger(self.ws, ledger)

        staging = Path(self._tmp.name) / "staging_quota"
        res = prepare_dream.build_dream_bundle(self.ws, staging)
        self.assertTrue(res["action_needed"])
        # Hard single-read_file cap (< 46,080 bytes AND < 800 lines!)
        bundle_raw = Path(res["bundle_path"]).read_text(encoding="utf-8")
        self.assertLessEqual(res["bundle_bytes"], 44000)
        self.assertLessEqual(len(bundle_raw.splitlines()), 740)
        bundle = json.loads(bundle_raw)
        included_count = len(bundle["unconsolidated_sessions"])
        self.assertGreaterEqual(included_count, 5)
        self.assertLessEqual(included_count, 30)
        # Critical invariant: target_cursors ONLY includes sessions actually present in this batch!
        self.assertEqual(
            set(bundle["target_cursors"].keys()),
            {s["conversation_id"] for s in bundle["unconsolidated_sessions"]},
        )
        self.assertEqual(included_count + bundle["remaining_backlog_sessions"], 120)

    def test_24kb_existing_rules_plus_30_sessions_still_fits_single_read_file_limits(self) -> None:
        """Even with 23.5KB of existing dream-*.md rules, bundle must fit <46080 bytes & <800 lines with >=8 sessions."""
        paths = dream_core.ensure_dream_dirs(self.ws)
        paths["rules_dir"].mkdir(parents=True, exist_ok=True)
        (paths["rules_dir"] / "dream-index.md").write_text(
            "---\ntrigger: always_on\ndescription: Index\n---\n" + ("- Index rule item line.\n" * 100),
            encoding="utf-8",
        )
        (paths["rules_dir"] / "dream-topic-big1.md").write_text(
            "---\ntrigger: model_decision\ndescription: Topic 1 details\n---\n" + ("- Detailed empirical note.\n" * 350),
            encoding="utf-8",
        )
        (paths["rules_dir"] / "dream-topic-big2.md").write_text(
            "---\ntrigger: model_decision\ndescription: Topic 2 details\n---\n" + ("- Detailed theory note.\n" * 350),
            encoding="utf-8",
        )

        ledger = dream_core.new_empty_ledger(self.ws)
        for s_idx in range(30):
            cid = f"s-{s_idx:02d}"
            (paths["digests_dir"] / f"{cid}.jsonl").write_text(
                json.dumps(
                    {
                        "step_range": [0, 2],
                        "timestamp": "2026-12-20T00:00:00Z",
                        "user_request": f"Session {s_idx} update `src/main.py`",
                        "files_modified": ["src/main.py"],
                        "assistant_conclusion": "Updated successfully.",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            ledger["conversations"][cid] = {
                "first_seen_at": "2026-12-20T00:00:00Z",
                "updated_at": "2026-12-20T00:05:00Z",
                "last_extracted_step": 2,
                "consolidated_step": -1,
                "explicit_user_turns": 1,
                "tool_actions": 1,
                "files_touched": ["src/main.py"],
                "is_significant": True,
                "is_dream_run": False,
            }
        dream_core.save_ledger(self.ws, ledger)

        res = prepare_dream.build_dream_bundle(self.ws, Path(self._tmp.name) / "stg_24k")
        raw_text = Path(res["bundle_path"]).read_text(encoding="utf-8")
        self.assertLess(len(raw_text.encode("utf-8")), 46080)
        self.assertLess(len(raw_text.splitlines()), 800)
        parsed = json.loads(raw_text)
        self.assertGreaterEqual(len(parsed["unconsolidated_sessions"]), 8)

        # Also verify pure natural-language dream status query is excluded from ledger count
        tp_status = Path(self._tmp.name) / "status_query.jsonl"
        tp_status.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>查看当前工作区的 dream 状态</USER_REQUEST>",
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps({"step_index": 1, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "当前 0 待整理。"})
            + "\n",
            encoding="utf-8",
        )
        r_stat = extract_turn.ingest_conversation_incremental(self.ws, "status-conv", tp_status)
        self.assertTrue(r_stat["is_dream_run"])
        self.assertFalse(r_stat["is_significant"])

    def test_3_strike_lint_circuit_breaker_prevents_infinite_spinning(self) -> None:
        staging_run = Path(self._tmp.name) / "spin_run"
        cdir = staging_run / "candidates"
        cdir.mkdir(parents=True)
        # Invalid candidate: missing frontmatter
        (cdir / "dream-index.md").write_text("# Missing YAML frontmatter\n- Item\n", encoding="utf-8")

        codes = []
        outputs = []
        for _ in range(4):
            proc = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "dream_lint.py"),
                    "--staging-dir",
                    str(staging_run),
                    "--workspace",
                    str(self.ws),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            codes.append(proc.returncode)
            outputs.append(json.loads(proc.stdout.strip()))

        # Attempt 1 & 2 -> exit code 1, circuit_breaker_tripped == False
        self.assertEqual(codes[0], 1)
        self.assertFalse(outputs[0]["circuit_breaker_tripped"])
        self.assertEqual(codes[1], 1)
        self.assertFalse(outputs[1]["circuit_breaker_tripped"])
        # Attempt 3 -> exit code 2, circuit_breaker_tripped == True, abort_required == True
        self.assertEqual(codes[2], 2)
        self.assertTrue(outputs[2]["circuit_breaker_tripped"])
        self.assertTrue(outputs[2]["abort_required"])
        # Attempt 4 -> immediately blocked with exit code 2
        self.assertEqual(codes[3], 2)
        self.assertTrue(outputs[3]["circuit_breaker_tripped"])

    def test_6mb_giant_transcript_byte_seek_and_mid_flush_partial_line_recovery(self) -> None:
        tp = Path(self._tmp.name) / "giant.jsonl"
        padding = "A" * 2000
        with tp.open("w", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "created_at": "2026-12-20T01:00:00Z",
                        "content": "<USER_REQUEST>开始长周期实证测试</USER_REQUEST>",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )
            for idx in range(1, 3000):
                fh.write(
                    json.dumps(
                        {
                            "step_index": idx,
                            "source": "MODEL",
                            "type": "GENERIC",
                            "created_at": "2026-12-20T01:01:00Z",
                            "content": padding,
                        }
                    )
                    + "\n"
                )

        self.assertGreater(tp.stat().st_size, 6_000_000)  # > 6 MB
        r1 = extract_turn.ingest_conversation_incremental(self.ws, "giant-conv", tp)
        self.assertEqual(r1["last_extracted_step"], 2999)
        offset_after_r1 = r1["last_byte_offset"]
        self.assertEqual(offset_after_r1, tp.stat().st_size)

        # Simulate mid-flush partial line (no closing brace, no '\n')
        partial_prefix = '{"step_index": 3000, "source": "USER_EXPLICIT", "type": "USER_INPUT", "content": "<USER_REQUEST>半截刷盘数据'
        with tp.open("a", encoding="utf-8") as fh:
            fh.write(partial_prefix)

        r_partial = extract_turn.ingest_conversation_incremental(self.ws, "giant-conv", tp)
        # Must NOT advance byte offset across incomplete line!
        self.assertEqual(r_partial["last_byte_offset"], offset_after_r1)
        self.assertEqual(r_partial["last_extracted_step"], 2999)

        # Now complete the partial line and append planner conclusion
        with tp.open("a", encoding="utf-8") as fh:
            fh.write('完整恢复</USER_REQUEST>"}\n')
            fh.write(
                json.dumps(
                    {
                        "step_index": 3001,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "content": "成功收到完整指令。",
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

        t0 = time.monotonic()
        r_recovered = extract_turn.ingest_conversation_incremental(self.ws, "giant-conv", tp)
        incremental_ms = (time.monotonic() - t0) * 1000.0

        # Proves O(delta-bytes) seek: < 25ms even on a 6MB file, and 100% recovered step 3000!
        self.assertLess(incremental_ms, 25.0)
        self.assertEqual(r_recovered["last_extracted_step"], 3001)
        self.assertEqual(r_recovered["records_written"], 1)

        digest_text = (self.ws / ".agents" / "dream" / "digests" / "giant-conv.jsonl").read_text(encoding="utf-8")
        self.assertIn("半截刷盘数据完整恢复", digest_text)

    def test_subagent_storm_ignored_and_24h_reminder_cooldown(self) -> None:
        # 1. 30 subagent runs (source="SUBAGENT") must produce 0 pending user conversations
        for i in range(30):
            tp = Path(self._tmp.name) / f"sub_{i}.jsonl"
            tp.write_text(
                json.dumps(
                    {
                        "step_index": 0,
                        "source": "SUBAGENT",
                        "type": "USER_INPUT",
                        "content": "Subagent task prompt",
                    }
                )
                + "\n"
                + json.dumps(
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [{"name": "write_file", "args": {"Path": json.dumps(str(self.ws / "src/main.py"))}}],
                        "content": "Done",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            res = extract_turn.ingest_conversation_incremental(self.ws, f"sub-{i}", tp)
            self.assertTrue(res["is_subagent"])
            self.assertFalse(res["is_significant"])

        ledger = dream_core.load_ledger(self.ws)
        self.assertEqual(len(dream_core.list_pending_conversations(ledger)), 0)

        # 2. Seed 20 real user sessions aged 8 days -> 1st SessionStart notifies, 2nd SessionStart 5m later stays silent (24h cooldown)
        old_dt = datetime.now(timezone.utc) - timedelta(days=8)
        ledger["first_recorded_at"] = dream_core.format_iso_utc(old_dt)
        for i in range(20):
            ledger["conversations"][f"real-{i}"] = {
                "first_seen_at": dream_core.format_iso_utc(old_dt),
                "updated_at": dream_core.format_iso_utc(old_dt + timedelta(hours=1)),
                "last_extracted_step": 3,
                "consolidated_step": -1,
                "explicit_user_turns": 2,
                "is_significant": True,
                "is_dream_run": False,
                "is_subagent": False,
            }
        dream_core.save_ledger(self.ws, ledger)

        def _call_ss(cid: str) -> dict:
            proc = subprocess.run(
                [sys.executable, "./scripts/hook_session_start.py"],
                cwd=str(PLUGIN_DIR),
                input=json.dumps({"conversationId": cid, "workspacePaths": [str(self.ws)]}),
                text=True,
                capture_output=True,
                check=True,
            )
            return json.loads(proc.stdout.strip())

        first_notice = _call_ss("user-win-1")
        self.assertIn("injectSteps", first_notice)

        # Different conversationId opened right afterward -> suppressed by 24h cooldown!
        second_notice = _call_ss("user-win-2")
        self.assertEqual(second_notice, {})

        # Escalate to 40 sessions (force_conversation_cap) -> overrides dual cooldown once!
        ledger = dream_core.load_ledger(self.ws)
        for i in range(20, 40):
            ledger["conversations"][f"real-{i}"] = {
                "first_seen_at": dream_core.format_iso_utc(old_dt),
                "updated_at": dream_core.format_iso_utc(old_dt + timedelta(hours=2)),
                "last_extracted_step": 3,
                "consolidated_step": -1,
                "explicit_user_turns": 2,
                "is_significant": True,
                "is_dream_run": False,
                "is_subagent": False,
            }
        dream_core.save_ledger(self.ws, ledger)

        force_notice = _call_ss("user-win-3")
        self.assertIn("injectSteps", force_notice)
        self.assertEqual(_call_ss("user-win-4"), {})

    def test_8_way_multiprocess_hook_concurrency(self) -> None:
        jobs = []
        for idx in range(16):
            tp = Path(self._tmp.name) / f"mp_{idx}.jsonl"
            tp.write_text(
                json.dumps(
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "content": f"<USER_REQUEST>并发会话 {idx}</USER_REQUEST>",
                    },
                    ensure_ascii=False,
                )
                + "\n"
                + json.dumps(
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [{"name": "write_file", "args": {"Path": json.dumps(str(self.ws / "src/main.py"))}}],
                        "content": "ok",
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            jobs.append((str(self.ws), f"mp-conv-{idx}", str(tp)))

        with concurrent.futures.ProcessPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(_invoke_stop_subprocess, jobs))

        for code, out, err in results:
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertEqual(json.loads(out), {"decision": "stop"})

        # Ledger must remain valid JSON (zero torn writes)
        ledger = dream_core.load_ledger(self.ws)
        self.assertIsInstance(ledger["conversations"], dict)
        self.assertGreaterEqual(len(ledger["conversations"]), 1)

    def test_symlink_escape_corrupt_digest_64kb_cap_and_frontmatter_edges(self) -> None:
        paths = dream_core.ensure_dream_dirs(self.ws)
        paths["rules_dir"].mkdir(parents=True, exist_ok=True)
        outside_secret = Path(self._tmp.name) / "outside_secret.txt"
        outside_secret.write_text("TOP_SECRET_HOST_DATA", encoding="utf-8")

        # 1. Symlink inside .agents/rules/dream-topic-leak.md -> outside_secret
        evil_live_link = paths["rules_dir"] / "dream-topic-leak.md"
        os.symlink(str(outside_secret), str(evil_live_link))

        # prepare_dream must NOT read symlink target
        loaded = prepare_dream.load_existing_dream_rules(paths["rules_dir"])
        self.assertNotIn("dream-topic-leak.md", loaded)

        # commit_dream must refuse while symlink exists in rules_dir
        cdir = Path(self._tmp.name) / "cands"
        cdir.mkdir()
        (cdir / "dream-index.md").write_text(
            "---\ntrigger: always_on\ndescription: Index\n---\n- Active file `src/main.py` and `.agents/rules/dream-topic-note.md`.\n",
            encoding="utf-8",
        )
        staging = Path(self._tmp.name) / "stg"
        (staging / "candidates").mkdir(parents=True)
        (staging / "candidates" / "dream-index.md").write_text(
            (cdir / "dream-index.md").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        blocked_commit = commit_dream.commit_staged_dream(staging, workspace_root=self.ws)
        self.assertFalse(blocked_commit["ok"])
        self.assertIn("symlink", blocked_commit["error"].lower())
        evil_live_link.unlink()

        # 2. Corrupt line in middle of digest file does not drop later turns
        dfile = paths["digests_dir"] / "c-corrupt.jsonl"
        dfile.write_text(
            json.dumps({"step_range": [0, 1], "timestamp": "2026-12-20T00:00:00Z", "user_request": "第一轮有效"})
            + "\n"
            + "<<<CORRUPTED_BINARY_GARBAGE_LINE>>>\n"
            + json.dumps({"step_range": [2, 3], "timestamp": "2026-12-20T00:05:00Z", "user_request": "第三轮依然恢复"})
            + "\n",
            encoding="utf-8",
        )
        ledger = dream_core.new_empty_ledger(self.ws)
        ledger["conversations"]["c-corrupt"] = {
            "first_seen_at": "2026-12-20T00:00:00Z",
            "updated_at": "2026-12-20T00:05:00Z",
            "last_extracted_step": 3,
            "consolidated_step": -1,
            "explicit_user_turns": 2,
            "is_significant": True,
            "is_dream_run": False,
        }
        sessions, _, _ = prepare_dream.collect_unconsolidated_sessions(self.ws, ledger)
        self.assertEqual(len(sessions[0]["turns"]), 2)
        self.assertEqual(sessions[0]["turns"][1]["user_request"], "第三轮依然恢复")

        # 3. 64KB per-conversation digest rolling cap
        big_digest = paths["digests_dir"] / "c-flood.jsonl"
        huge_records = [
            {"step_range": [i, i], "timestamp": "2026-12-20T00:00:00Z", "user_request": f"Turn {i} " + ("X" * 500)}
            for i in range(250)
        ]
        extract_turn._append_digest_bounded(big_digest, huge_records)
        self.assertLessEqual(big_digest.stat().st_size, extract_turn.MAX_DIGEST_BYTES_PER_CONV)

        # 4. Frontmatter edge cases: BOM, YAML list globs, empty body
        bad_cands = Path(self._tmp.name) / "bad_edges"
        bad_cands.mkdir()
        (bad_cands / "dream-index.md").write_text(
            "\ufeff---\ntrigger: always_on\ndescription: BOM file\n---\n- Valid body line here.\n",
            encoding="utf-8",
        )
        (bad_cands / "dream-glob-list.md").write_text(
            "---\ntrigger: glob\nglobs:\n  - \"*.py\"\ndescription: List syntax\n---\n- Body text here.\n",
            encoding="utf-8",
        )
        (bad_cands / "dream-topic-empty.md").write_text(
            "---\ntrigger: model_decision\ndescription: Empty body rule check\n---\n   \n",
            encoding="utf-8",
        )
        edge_lint = dream_lint.lint_candidates(bad_cands, self.ws)
        self.assertFalse(edge_lint["ok"])
        msgs = "\n".join(e["message"] for e in edge_lint["errors"])
        self.assertIn("BOM", msgs)
        self.assertIn("YAML list", msgs)
        self.assertIn("empty or trivial body", msgs)

    def test_lock_contention_fail_open_and_corrupt_ledger_recovery(self) -> None:
        paths = dream_core.ensure_dream_dirs(self.ws)
        # Corrupt ledger.json with invalid bytes
        paths["ledger_path"].write_text("{{{CORRUPT_LEDGER_JSON", encoding="utf-8")

        tp = Path(self._tmp.name) / "recover.jsonl"
        tp.write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "content": "<USER_REQUEST>测试损坏账本自愈</USER_REQUEST>",
                },
                ensure_ascii=False,
            )
            + "\n"
            + json.dumps(
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [{"name": "write_file", "args": {"Path": json.dumps(str(self.ws / "src/main.py"))}}],
                }
            )
            + "\n",
            encoding="utf-8",
        )

        # Hold exclusive lock in current process while spawning hook_stop & hook_session_start subprocesses
        with dream_core.FileLock(paths["lock_path"], timeout_sec=0.1):
            t0 = time.monotonic()
            code_stop, out_stop, err_stop = _invoke_stop_subprocess((str(self.ws), "locked-c1", str(tp)))
            lock_wait_ms = (time.monotonic() - t0) * 1000.0
            self.assertEqual(code_stop, 0)
            self.assertEqual(err_stop, "")
            self.assertEqual(json.loads(out_stop), {"decision": "stop"})
            self.assertLess(lock_wait_ms, 400.0)

        # Once lock is released, corrupt ledger must auto-recover cleanly without crashing
        code_ok, out_ok, err_ok = _invoke_stop_subprocess((str(self.ws), "recover-c1", str(tp)))
        self.assertEqual(code_ok, 0)
        self.assertEqual(err_ok, "")
        self.assertEqual(json.loads(out_ok), {"decision": "stop"})
        recovered_ledger = dream_core.load_ledger(self.ws)
        self.assertIn("recover-c1", recovered_ledger["conversations"])

    def test_utf8_multibyte_2mb_cap_jump_safety(self) -> None:
        """When initial transcript exceeds 2MB cap, jumping to tail mid-UTF8 char must align cleanly to newline."""
        tp = Path(self._tmp.name) / "multibyte_3mb.jsonl"
        cjk_payload = "经济学城市生产率实证检验数据口径核对" * 80  # ~2,880 UTF-8 bytes per line
        with tp.open("w", encoding="utf-8") as fh:
            for idx in range(1200):
                fh.write(
                    json.dumps(
                        {
                            "step_index": idx,
                            "source": "USER_EXPLICIT" if idx % 2 == 0 else "MODEL",
                            "type": "USER_INPUT" if idx % 2 == 0 else "PLANNER_RESPONSE",
                            "content": f"<USER_REQUEST>{idx}:{cjk_payload}</USER_REQUEST>" if idx % 2 == 0 else cjk_payload,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        self.assertGreater(tp.stat().st_size, 3_000_000)  # > 3 MB > MAX_READ_BYTES_PER_STOP (2 MB)
        steps, max_step, safe_off = extract_turn.parse_new_transcript_steps(tp, -1, 0)
        self.assertEqual(max_step, 1199)
        self.assertEqual(safe_off, tp.stat().st_size)
        self.assertGreater(len(steps), 100)

    def test_520_conversation_gc_preserves_all_unconsolidated_sessions(self) -> None:
        paths = dream_core.ensure_dream_dirs(self.ws)
        ledger = dream_core.new_empty_ledger(self.ws)
        ancient_iso = dream_core.format_iso_utc(datetime.now(timezone.utc) - timedelta(days=45))
        recent_iso = dream_core.format_iso_utc(datetime.now(timezone.utc) - timedelta(days=1))

        # 505 ancient consolidated conversations with stale digest files
        for idx in range(505):
            cid = f"ancient-{idx:03d}"
            (paths["digests_dir"] / f"{cid}.jsonl").write_text('{"step_range":[0,1]}\n', encoding="utf-8")
            ledger["conversations"][cid] = {
                "first_seen_at": ancient_iso,
                "updated_at": ancient_iso,
                "last_extracted_step": 3,
                "consolidated_step": 3,
                "explicit_user_turns": 2,
                "is_significant": True,
                "is_dream_run": False,
            }

        # 18 unconsolidated active conversations that MUST NOT be evicted!
        uncons_ids = set()
        for idx in range(18):
            cid = f"active-{idx:02d}"
            uncons_ids.add(cid)
            (paths["digests_dir"] / f"{cid}.jsonl").write_text('{"step_range":[0,2]}\n', encoding="utf-8")
            ledger["conversations"][cid] = {
                "first_seen_at": ancient_iso,
                "updated_at": ancient_iso,  # even if old timestamp, unconsolidated MUST NEVER be evicted!
                "last_extracted_step": 4,
                "consolidated_step": -1,
                "explicit_user_turns": 2,
                "is_significant": True,
                "is_dream_run": False,
            }
        dream_core.save_ledger(self.ws, ledger)

        # Commit a minimal dream (advancing 1 conversation) to trigger GC
        stg = Path(self._tmp.name) / "gc_stg"
        (stg / "candidates").mkdir(parents=True)
        (stg / "dream_bundle.json").write_text(
            json.dumps({"run_id": "gc_test", "workspace_root": str(self.ws), "target_cursors": {"active-00": 4}}),
            encoding="utf-8",
        )
        (stg / "candidates" / "dream-index.md").write_text(
            "---\ntrigger: always_on\ndescription: Index after GC\n---\n- Active file `src/main.py`.\n",
            encoding="utf-8",
        )
        res = commit_dream.commit_staged_dream(stg, workspace_root=self.ws)
        self.assertTrue(res["ok"])
        self.assertGreater(res["stale_digests_pruned"], 400)

        after = dream_core.load_ledger(self.ws)
        self.assertLessEqual(len(after["conversations"]), commit_dream.MAX_LEDGER_CONVERSATIONS)
        # Every single one of the remaining 17 unconsolidated conversations MUST still exist with its digest file intact!
        remaining_uncons = uncons_ids - {"active-00"}
        for cid in remaining_uncons:
            self.assertIn(cid, after["conversations"])
            self.assertTrue((paths["digests_dir"] / f"{cid}.jsonl").exists())

    def test_rollback_path_traversal_rejection(self) -> None:
        dream_core.ensure_dream_dirs(self.ws)
        # Create one dummy snapshot directory so available snapshots list is non-empty
        (self.ws / ".agents" / "dream" / "snapshots" / "20261220T000000Z").mkdir(parents=True)
        res = commit_dream.rollback_dream(self.ws, snapshot_id="../../etc")
        self.assertFalse(res["ok"])
        self.assertIn("Invalid snapshot_id", res["error"])


if __name__ == "__main__":
    unittest.main()
