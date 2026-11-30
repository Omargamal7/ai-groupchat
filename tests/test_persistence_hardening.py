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
