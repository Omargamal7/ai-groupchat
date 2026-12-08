"""Fault-injection tests; all writes target isolated temporary homes."""
import copy
import json
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_http_e2e import _ServerTestBase
from tests.fakes import FakeRunners


class PersistenceTests(_ServerTestBase):
    def test_atomic_replace_failure_preserves_old_file_and_cleans_temp(self):
        from aigc import config
        path = self.tmp_path / "durable.json"
        path.write_text('{"old":true}')
        with patch.object(config.os, "replace", side_effect=OSError("injected")):
            with self.assertRaises(OSError):
                config.atomic_write_json(path, {"new": True})
        self.assertEqual(path.read_text(), '{"old":true}')
        self.assertFalse(list(path.parent.glob(".tmp-*")))

    def test_corrupt_config_preserved_and_recovered(self):
        from aigc import config
        raw = b'{"token":"synthetic-test-token",'
        config.CONFIG_PATH.write_bytes(raw)
        restored = config.load_config()
        self.assertTrue(restored["token"])
        copies = list(config.CONFIG_PATH.parent.glob("config.json.corrupt-*"))
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0].read_bytes(), raw)
        self.assertEqual(json.loads(config.CONFIG_PATH.read_text()), restored)

    def test_corrupt_current_chat_does_not_prevent_startup(self):
        from aigc import config
        from aigc.chat.app import App
        path = self.app.chat.path
        raw = b'{"broken":'
        path.write_bytes(raw)
        other = App()
        self.assertNotEqual(other.chat.id, self.app.chat.id)
        copies = list(path.parent.glob(path.name + ".corrupt-*"))
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0].read_bytes(), raw)

    def test_nonobject_config_and_chat_are_recovered(self):
        from aigc import config
        from aigc.storage.chats import Chat
        config.CONFIG_PATH.write_text("[]")
        self.assertIsInstance(config.load_config(), dict)
        self.app.chat.path.write_text("[]")
        self.assertIsNone(Chat.load(self.app.chat.id))

    def test_failed_user_save_does_not_claim_turn_or_consume_upload(self):
        chat = self.app.chat
        attachment = self.app.save_upload("note.txt", b"note")
        uid = attachment["id"]
        before = (chat.seq, chat.title, copy.deepcopy(chat.messages))
        fakes = FakeRunners()
        with fakes.patched(self.gc), patch.object(chat, "save", side_effect=OSError("injected disk failure")):
            ok, _ = self.app.start_turn("@gpt hello", "reply", [uid])
        self.assertFalse(ok)
        self.assertFalse(self.app.busy)
        self.assertEqual((chat.seq, chat.title, chat.messages), before)
        self.assertIn(uid, self.app.pending_uploads)
        self.assertEqual(fakes.calls, [])
        with fakes.patched(self.gc):
            self.assertTrue(self.app.start_turn("@gpt hello", "reply", [uid])[0])
            self._wait_idle()

    def test_failed_background_error_note_releases_busy(self):
        chat = self.app.chat
        with self.app.state_lock:
            self.app._claim()
        def fail(_):
            raise OSError("injected job failure")
        with patch.object(chat, "save", side_effect=OSError("disk unavailable")):
            self.app._spawn(chat, fail)
            self._wait_idle()
        self.assertFalse(self.app.busy)

    def test_restart_clears_stale_retry_without_removing_original_reply(self):
        from aigc.chat.app import App
        self.app.chat.add("gpt", "Original answer", meta={"retrying": True})
        chat_id = self.app.chat.id
        restarted = App()
        self.assertEqual(restarted.chat.id, chat_id)
        self.assertEqual(restarted.chat.messages[-1]["text"], "Original answer")
        self.assertNotIn("retrying", restarted.chat.messages[-1]["meta"])
        self.assertTrue(restarted.chat.messages[-1]["meta"]["retry_interrupted"])

    def test_config_update_is_transactional(self):
        before = copy.deepcopy(self.app.cfg)
        with self.assertRaises(ValueError):
            self.app.update_cfg({"user_name":"changed", "timeout_sec":"not a number"})
        self.assertEqual(self.app.cfg, before)
        from aigc import config
        with patch.object(config, "atomic_write_json", side_effect=OSError("disk unavailable")):
            with self.assertRaises(OSError):
                self.app.update_cfg({"user_name":"changed"})
        self.assertEqual(self.app.cfg, before)

    def test_memory_http_failure_preserves_existing_content(self):
        from aigc import config
        config.MEMORY_PATH.write_text("old")
        with patch.object(config.os, "replace", side_effect=OSError("disk unavailable")):
            status, _, _ = self._api_post("/api/memory", {"text":"new"}, token=self.token)
        self.assertEqual(status, 503)
        self.assertEqual(config.MEMORY_PATH.read_text(), "old")


class ExperiencePersistenceTests(unittest.TestCase):
    def test_feedback_and_append_use_same_path_lock(self):
        from aigc.core.experience import Experience
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "experience.jsonl"
            writer, feedback = Experience(path), Experience(path)
            writer.record({"trace_id":"original"})
            entered, release, appended = threading.Event(), threading.Event(), threading.Event()
            real_read = feedback._read_feedback_lines
            def paused_read():
                rows = real_read()
                entered.set()
                if not release.wait(5): raise RuntimeError("test synchronization")
                return rows
            with patch.object(feedback, "_read_feedback_lines", side_effect=paused_read):
                a = threading.Thread(target=lambda: feedback.record_feedback("original","up"))
                def append():
                    writer.record({"trace_id":"concurrent"})
                    appended.set()
                b = threading.Thread(target=append)
                a.start()
                self.assertTrue(entered.wait(3))
                b.start()
                try:
                    self.assertFalse(appended.wait(.15))
                finally:
                    release.set()
                    a.join(3)
                    b.join(3)
            self.assertFalse(a.is_alive() or b.is_alive())
            rows = {r["trace_id"]:r for r in writer.entries()}
            self.assertEqual(set(rows), {"original","concurrent"})
            self.assertEqual(rows["original"]["user_feedback"], "up")

    def test_feedback_preserves_malformed_bytes_and_unicode_separator(self):
        from aigc.core.experience import Experience
        from aigc.evaluation.sources import read_experience
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "experience.jsonl"
            exp = Experience(path)
            exp.record({"trace_id":"good", "category":"a\u2028b"})
            malformed = b"\xffbroken\n"
            with path.open("ab") as f:
                f.write(malformed)
            self.assertTrue(exp.record_feedback("good","up"))
            self.assertIn(malformed, path.read_bytes())
            self.assertEqual(exp.entries()[0]["category"], "a\u2028b")
            rows, stats = read_experience(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(stats["malformed"], 1)


class ChatsIndexTests(_ServerTestBase):
    def test_list_chats_uses_index_without_full_parsing_chat_files(self):
        import stat
        from aigc.storage import chats as chats_mod

        c1 = chats_mod.Chat("20261208-100001-aaaaaa")
        c1.add("user", "First indexed thread")
        c1.add("gpt", "Reply with session", meta={"cli_session": {"cli": "codex", "id": "sess-1"}})

        c2 = chats_mod.Chat("20261208-100002-bbbbbb")
        c2.add("user", "Second indexed thread")

        idx_path = chats_mod.chats_index_path()
        self.assertTrue(idx_path.is_file())
        self.assertEqual(stat.S_IMODE(idx_path.stat().st_mode), 0o600)

        # Warm the index once (if any default startup chat wasn't indexed yet), then assert 0 chat parses.
        baseline = chats_mod.list_chats()
        by_id = {row["id"]: row for row in baseline}
        self.assertEqual(by_id[c1.id]["title"], "First indexed thread")
        self.assertEqual(by_id[c1.id]["count"], 2)
        self.assertEqual(by_id[c1.id]["cli_sessions"], 1)
        self.assertEqual(by_id[c2.id]["title"], "Second indexed thread")
        self.assertEqual(by_id[c2.id]["count"], 1)

        with patch.object(chats_mod, "_summarize_chat_file", side_effect=AssertionError("must not full-parse chat files")):
            cached = chats_mod.list_chats()
        self.assertEqual(cached, baseline)

    def test_chats_index_save_delete_corrupt_rebuild_and_external_reconcile(self):
        import stat
        from aigc import config
        from aigc.storage import chats as chats_mod

        c1 = chats_mod.Chat("20261208-110001-111111")
        c1.add("user", "Thread alpha")
        c2 = chats_mod.Chat("20261208-110002-222222")
        c2.add("user", "Thread beta")

        # Update c1 incrementally and delete c2; list_chats() must reflect both without re-parsing c1.
        c1.add("claude", "Response")
        chats_mod.delete_chat(c2.id)
        rows = {r["id"]: r for r in chats_mod.list_chats()}
        self.assertIn(c1.id, rows)
        self.assertEqual(rows[c1.id]["count"], 2)
        self.assertNotIn(c2.id, rows)

        # Corrupt index -> lazy rebuild recovers metadata and rewrites valid 0o600 JSON.
        idx_path = chats_mod.chats_index_path()
        idx_path.write_text("{corrupt-json", encoding="utf-8")
        rebuilt = {r["id"]: r for r in chats_mod.list_chats()}
        self.assertIn(c1.id, rebuilt)
        self.assertEqual(rebuilt[c1.id]["title"], "Thread alpha")
        self.assertEqual(rebuilt[c1.id]["count"], 2)
        self.assertEqual(stat.S_IMODE(idx_path.stat().st_mode), 0o600)
        self.assertIsInstance(json.loads(idx_path.read_text(encoding="utf-8")), dict)

        # Missing index -> lazy rebuild recreates it.
        idx_path.unlink()
        recreated = {r["id"]: r for r in chats_mod.list_chats()}
        self.assertIn(c1.id, recreated)
        self.assertTrue(idx_path.is_file())

        # Out-of-sync external chat file on disk -> only the new file is parsed; c1 is NOT re-parsed.
        ext_id = "20261208-110003-333333"
        ext_path = config.CHATS_DIR / f"{ext_id}.json"
        ext_path.write_text(json.dumps({
            "id": ext_id,
            "title": "External file",
            "created": 1700000000.0,
            "messages": [{"seq": 1, "role": "user", "kind": "msg", "text": "External file"}],
        }), encoding="utf-8")
        parsed_paths = []
        real_summarize = chats_mod._summarize_chat_file

        def spy_summarize(path, mtime_ns, size):
            parsed_paths.append(path.name)
            return real_summarize(path, mtime_ns, size)

        with patch.object(chats_mod, "_summarize_chat_file", side_effect=spy_summarize):
            synced = {r["id"]: r for r in chats_mod.list_chats()}
        self.assertIn(ext_id, synced)
        self.assertEqual(synced[ext_id]["title"], "External file")
        self.assertEqual(parsed_paths, [f"{ext_id}.json"])


class UsageStoreTests(unittest.TestCase):
    def test_usage_store_persistence_permissions_and_reload(self):
        import stat
        import tempfile
        from aigc.core.budget import UsageStore

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "usage.json"
            store = UsageStore(path)
            ev1 = store.record(
                aid="gpt",
                chat_id="chat-1",
                vendor="openai",
                model="gpt-5",
                billing_pool="subscription",
                stage="reply",
                kind="chat",
                duration_ms=1250,
                prompt_chars=400,
                response_chars=180,
                ok=True,
                timestamp=1_700_000_000.0,
            )
            ev2 = store.record(
                aid="acp-or-gemma-31b",
                chat_id="chat-2",
                vendor="openrouter",
                model="openrouter/google/gemma-4-31b-it:free",
                billing_pool="free",
                stage="verify",
                kind="review",
                duration_ms=420,
                prompt_chars=900,
                response_chars=0,
                ok=False,
                error="429 rate limit",
                timestamp=1_700_000_100.0,
            )
            self.assertTrue(path.is_file())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertFalse(list(path.parent.glob(".tmp-usage-*")))

            reloaded = UsageStore(path)
            recent = reloaded.recent(limit=10)
            self.assertEqual(len(recent), 2)
            # Newest first
            self.assertEqual(recent[0], ev2)
            self.assertEqual(recent[1], ev1)
            self.assertEqual(len(reloaded.recent(limit=10, chat_id="chat-1")), 1)
            self.assertEqual(len(reloaded.recent(limit=10, billing_pool="free")), 1)
            self.assertEqual(reloaded.recent(limit=0), [])

    def test_usage_store_summary_window_aggregation_and_corrupt_recovery(self):
        import tempfile
        from aigc.core.budget import UsageStore

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "usage.json"
            now = 1_700_100_000.0
            store = UsageStore(path, max_events=5)
            # Old event outside 24h window
            store.record(
                aid="claude", chat_id="c-old", vendor="anthropic", model="sonnet",
                billing_pool="subscription", stage="reply", kind="chat",
                duration_ms=500, prompt_chars=100, response_chars=50, ok=True,
                timestamp=now - 48 * 3600,
            )
            # Two recent events inside 24h window
            store.record(
                aid="gpt", chat_id="c-new", vendor="openai", model="gpt-5",
                billing_pool="subscription", stage="reply", kind="chat",
                duration_ms=1000, prompt_chars=200, response_chars=120, ok=True,
                timestamp=now - 3600,
            )
            store.record(
                aid="gpt", chat_id="c-new", vendor="openai", model="gpt-5",
                billing_pool="subscription", stage="memo", kind="memo",
                duration_ms=500, prompt_chars=300, response_chars=0, ok=False,
                error="timeout", timestamp=now - 600,
            )

            s24 = store.summary(window_hours=24, now=now)
            self.assertEqual(s24["window_hours"], 24.0)
            self.assertEqual(s24["total_calls"], 2)
            self.assertEqual(s24["ok_calls"], 1)
            self.assertEqual(s24["error_calls"], 1)
            self.assertEqual(s24["total_duration_ms"], 1500)
            self.assertEqual(s24["avg_duration_ms"], 750.0)
            self.assertEqual(s24["total_prompt_chars"], 500)
            self.assertEqual(s24["total_response_chars"], 120)
            self.assertEqual(s24["by_aid"]["gpt"]["calls"], 2)
            self.assertEqual(s24["by_pool"]["subscription"]["error_calls"], 1)
            self.assertEqual(s24["by_stage"]["memo"]["calls"], 1)
            self.assertNotIn("claude", s24["by_aid"])

            s_all = store.summary(window_hours=None, now=now)
            self.assertEqual(s_all["total_calls"], 3)
            self.assertIn("claude", s_all["by_aid"])

            # Corrupt file on disk must not crash initialization.
            path.write_text("{broken", encoding="utf-8")
            recovered = UsageStore(path)
            self.assertEqual(recovered.recent(), [])

    def test_usage_store_thread_safety_and_kernel_purity(self):
        import ast
        import tempfile
        from aigc.core.budget import UsageStore

        # Kernel purity: aigc/core/budget.py must have ZERO imports from forbidden layers.
        budget_path = Path(__file__).resolve().parents[1] / "aigc" / "core" / "budget.py"
        tree = ast.parse(budget_path.read_text(encoding="utf-8"), filename=str(budget_path))
        forbidden = ("aigc.adapters", "aigc.config", "aigc.chat", "aigc.interfaces")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                names = [mod] + [f"{mod}.{a.name}" for a in node.names]
            else:
                continue
            for name in names:
                for bad in forbidden:
                    self.assertFalse(name == bad or name.startswith(bad + "."), f"forbidden import: {name}")

        # Thread safety across concurrent writers.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "usage.json"
            s1 = UsageStore(path)
            errors = []

            def worker(idx):
                try:
                    for j in range(10):
                        s1.record(aid=f"a-{idx}", chat_id="c", duration_ms=j, ok=True)
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
            self.assertEqual(errors, [])
            reloaded = UsageStore(path)
            self.assertEqual(len(reloaded.recent(limit=100)), 40)
