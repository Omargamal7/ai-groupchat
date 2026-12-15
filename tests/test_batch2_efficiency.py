"""Regression tests for Batch 2 efficiency fixes:
- Append-only JSONL UsageStore with periodic atomic compaction and legacy JSON migration
- Checkpoint-only team board persistence (cuts 6-task DAG board saves from 14 to 8 while keeping live SSE)
"""

import json
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aigc.chat.team import is_board_checkpoint
from aigc.core.budget import UsageStore
from tests.fakes import FakeRunners
from tests.test_http_e2e import _ServerTestBase


class AppendOnlyUsageStoreTests(unittest.TestCase):
    def test_append_only_jsonl_avoids_full_rewrite_until_compact_threshold(self):
        with tempfile.TemporaryDirectory(prefix="aigc-usage-jsonl-") as tmp:
            path = Path(tmp) / "usage.json"
            store = UsageStore(path, max_events=5, compact_threshold=8)
            compact_calls = []
            orig_compact = store._compact_locked

            def spy_compact():
                compact_calls.append(len(store._events))
                return orig_compact()

            with patch.object(store, "_compact_locked", side_effect=spy_compact):
                # First 7 records are pure O(1) appends (zero compactions).
                for i in range(7):
                    store.record(aid=f"a-{i}", chat_id="c1", duration_ms=i * 10, ok=True, timestamp=1000.0 + i)
                self.assertEqual(compact_calls, [])
                lines_before = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(lines_before), 7)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(len(store.recent(limit=20)), 5)

                # 8th record crosses compact_threshold (8) -> compacts atomically to max_events (5).
                store.record(aid="a-7", chat_id="c1", duration_ms=70, ok=True, timestamp=1007.0)
                self.assertEqual(compact_calls, [5])

            lines_after = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines_after), 5)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertFalse(list(path.parent.glob(".tmp-usage-*")))

            reloaded = UsageStore(path, max_events=5, compact_threshold=8)
            aids = [ev["aid"] for ev in reloaded.recent(limit=10)]
            self.assertEqual(aids, ["a-7", "a-6", "a-5", "a-4", "a-3"])

    def test_legacy_json_snapshot_migrates_cleanly_to_jsonl_without_loss(self):
        with tempfile.TemporaryDirectory(prefix="aigc-usage-legacy-") as tmp:
            path = Path(tmp) / "usage.json"
            legacy_payload = {
                "version": 1,
                "events": [
                    {"timestamp": 100.0, "aid": "gpt", "chat_id": "c1", "ok": True, "duration_ms": 50},
                    {"timestamp": 200.0, "aid": "claude", "chat_id": "c1", "ok": True, "duration_ms": 80},
                ],
            }
            path.write_text(json.dumps(legacy_payload, indent=2), encoding="utf-8")

            store = UsageStore(path, max_events=10, compact_threshold=15)
            self.assertEqual([e["aid"] for e in store.recent(limit=10)], ["claude", "gpt"])

            # Next record triggers one-time rewrite into clean JSONL.
            store.record(aid="gemini", chat_id="c1", duration_ms=90, ok=True, timestamp=300.0)
            raw_lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(raw_lines), 3)
            self.assertEqual([json.loads(ln)["aid"] for ln in raw_lines], ["gpt", "claude", "gemini"])

            reloaded = UsageStore(path, max_events=10, compact_threshold=15)
            self.assertEqual([e["aid"] for e in reloaded.recent(limit=10)], ["gemini", "claude", "gpt"])

    def test_malformed_jsonl_lines_skipped_and_clear_empties_file(self):
        with tempfile.TemporaryDirectory(prefix="aigc-usage-bad-") as tmp:
            path = Path(tmp) / "usage.json"
            good1 = json.dumps({"timestamp": 10.0, "aid": "gpt", "ok": True})
            good2 = json.dumps({"timestamp": 20.0, "aid": "claude", "ok": True})
            path.write_text(f"{good1}\n{{truncated-line\n{good2}\n", encoding="utf-8")

            store = UsageStore(path, max_events=10)
            self.assertEqual([e["aid"] for e in store.recent(limit=10)], ["claude", "gpt"])

            # Recording heals the file via atomic compaction.
            store.record(aid="gemini", timestamp=30.0)
            lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(lines), 3)

            store.clear()
            self.assertEqual(store.recent(limit=10), [])
            self.assertEqual(path.read_text(encoding="utf-8"), "")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_append_error_preserves_in_memory_state(self):
        with tempfile.TemporaryDirectory(prefix="aigc-usage-err-") as tmp:
            path = Path(tmp) / "usage.json"
            store = UsageStore(path, max_events=10)
            store.record(aid="gpt", timestamp=1.0)
            with patch.object(store, "_append_locked", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    store.record(aid="claude", timestamp=2.0)
            self.assertEqual([e["aid"] for e in store.recent(limit=10)], ["gpt"])


class CheckpointTeamBoardSavesTests(_ServerTestBase):
    def test_is_board_checkpoint_skips_running_only_launches(self):
        b0 = {
            "status": "running",
            "pending_question": None,
            "tasks": [
                {"id": "t1", "status": "pending", "output": ""},
                {"id": "t2", "status": "pending", "output": ""},
            ],
        }
        b_launch = {
            "status": "running",
            "pending_question": None,
            "tasks": [
                {"id": "t1", "status": "running", "output": ""},
                {"id": "t2", "status": "pending", "output": ""},
            ],
        }
        b_done = {
            "status": "running",
            "pending_question": None,
            "tasks": [
                {"id": "t1", "status": "done", "output": "res1"},
                {"id": "t2", "status": "running", "output": ""},
            ],
        }
        b_pause = {
            "status": "waiting_user",
            "pending_question": {"task_id": "t2", "agent": "gemini", "question": "Which branch?"},
            "tasks": [
                {"id": "t1", "status": "done", "output": "res1"},
                {"id": "t2", "status": "waiting_user", "question": "Which branch?", "output": ""},
            ],
        }
        b_end = dict(b_done, status="completed")

        self.assertTrue(is_board_checkpoint(None, b0))
        self.assertFalse(is_board_checkpoint(b0, b_launch))
        self.assertTrue(is_board_checkpoint(b0, b_done))
        self.assertTrue(is_board_checkpoint(b_done, b_pause))
        self.assertTrue(is_board_checkpoint(b_done, b_end))

    def test_six_task_dag_reduces_board_saves_from_14_to_8_while_keeping_live_sse(self):
        st_pan, _, _ = self._api_post("/api/panel", {
            "conversation_mode": "team",
            "participants": ["claude", "gpt", "gemini"],
            "leader": "claude",
            "team": {
                "orchestrator": "claude",
                "coordinator": "claude",
                "executors": ["gpt", "gemini"],
                "verifier": "",
                "policy": "always",
            },
        }, token=self.token)
        self.assertEqual(st_pan, 200)

        six_task_plan = {
            "action": "delegate",
            "tasks": [
                {"id": "t1", "title": "T1", "desc": "Do T1", "depends_on": []},
                {"id": "t2", "title": "T2", "desc": "Do T2", "depends_on": []},
                {"id": "t3", "title": "T3", "desc": "Do T3", "depends_on": ["t1"]},
                {"id": "t4", "title": "T4", "desc": "Do T4", "depends_on": ["t2"]},
                {"id": "t5", "title": "T5", "desc": "Do T5", "depends_on": ["t3"]},
                {"id": "t6", "title": "T6", "desc": "Do T6", "depends_on": ["t4", "t5"]},
            ],
            "assignments": [
                {"task": "t1", "agent": "gpt"},
                {"task": "t2", "agent": "gemini"},
                {"task": "t3", "agent": "gpt"},
                {"task": "t4", "agent": "gemini"},
                {"task": "t5", "agent": "gpt"},
                {"task": "t6", "agent": "gemini"},
            ],
        }

        fakes = FakeRunners()
        fakes.set_sequence("claude", [
            {"ok": True, "text": json.dumps(six_task_plan)},
            {"ok": True, "text": "Synthesized 6-task answer."},
        ])
        fakes.set_reply("gpt", "GPT result")
        fakes.set_reply("gemini", "Gemini result")

        board_events = []
        orig_bump = self.app._bump_state

        def spy_bump(event_type="state", payload=None):
            if event_type == "board":
                board_events.append(dict(payload or {}))
            return orig_bump(event_type, payload)

        save_calls = []
        orig_save = self.app.chat.save

        def spy_save():
            save_calls.append((
                len(self.app.chat.messages),
                (self.app.chat.team_board or {}).get("status"),
                sum(1 for t in ((self.app.chat.team_board or {}).get("tasks") or []) if t.get("status") == "done"),
            ))
            return orig_save()

        with fakes.patched(self.gc), \
             patch.object(self.app, "_bump_state", side_effect=spy_bump), \
             patch.object(self.app.chat, "save", side_effect=spy_save):
            st, _, _ = self._api_post("/api/send", {"text": "Run 6 tasks"}, token=self.token)
            self.assertEqual(st, 200)
            state = self._wait_idle(timeout=10.0)

        self.assertEqual(state["team_board"]["status"], "completed")
        self.assertEqual(state["messages"][-1]["text"], "Synthesized 6-task answer.")

        # Live SSE still fired for every board transition (14 from DAG + 1 post-synthesis bump = 15).
        self.assertEqual(len(board_events), 15)

        # Total saves during the turn: 1 user msg + 8 board checkpoints (start + 6 done + completed) + 1 final assistant msg = 10
        # (down from 1 + 14 + 1 = 16).
        board_only_saves = [s for s in save_calls if s[0] == 1 and s[1] is not None]
        self.assertEqual(len(board_only_saves), 8, f"Expected 8 board checkpoint saves, got {len(board_only_saves)}: {board_only_saves}")


if __name__ == "__main__":
    unittest.main()
