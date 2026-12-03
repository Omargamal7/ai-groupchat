"""Single and batch thread deletion + linked Antigravity (agy) CLI session cleanup."""
import importlib
import json
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.test_http_e2e import _ServerTestBase


class _FakeRunner:
    def __init__(self, lines):
        self._lines = lines

    def call(self, _aid, _cmd, _stdin, _timeout, _cwd, on_line):
        for line in self._lines:
            aborted = on_line(line)
            if aborted:
                return {"rc": 1, "out": "", "err": "", "aborted": aborted, "timed_out": False}
        return {"rc": 0, "out": "", "err": "", "aborted": "", "timed_out": False}


class _FakeDraft:
    def status(self, _s):
        pass

    def append(self, _t):
        pass


class GeminiSessionCaptureTests(unittest.TestCase):
    def test_run_gemini_captures_conversation_id_into_cli_session(self):
        gem = importlib.import_module("aigc.adapters.gemini")
        conv_id = "d74d2873-9c14-4328-9101-51731c42c6f2"
        lines = [
            json.dumps({
                "event": "init",
                "conversation_id": conv_id,
                "init": {"agent": "groupchat-normal", "model": "gemini-4-neon-medium"},
            }),
            json.dumps({
                "event": "result",
                "result": {
                    "conversation_id": conv_id,
                    "status": "SUCCESS",
                    "response": "Hello from Gemini",
                },
            }),
        ]
        res = gem.run_gemini(
            _FakeRunner(lines),
            "/usr/bin/agy",
            {"mode": "normal", "model": "gemini-4-neon-medium", "effort": "", "full": False, "web": False},
            Path("."),
            "rules",
            "convo",
            30,
            _FakeDraft(),
            {"dirs": []},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["meta"].get("cli_session"), {"cli": "agy", "id": conv_id})

    def test_delete_agy_conversations_filters_flags_and_calls_cli(self):
        gem = importlib.import_module("aigc.adapters.gemini")
        valid_id = "1ded3ac9-6f03-4449-9d24-10691495a155"
        fake_proc = subprocess.CompletedProcess(
            args=["agy"],
            returncode=0,
            stdout="Deleted 1 conversation(s), reclaimed 512.0 KB.\n",
            stderr="",
        )
        with patch.object(gem.subprocess, "run", return_value=fake_proc) as m_run:
            out = gem.delete_agy_conversations(["--older-than", "../bad", valid_id, valid_id], binp="/fake/agy")
        self.assertTrue(out["ok"])
        self.assertEqual(out["attempted"], 1)
        self.assertEqual(out["deleted"], 1)
        self.assertEqual(out["ids"], [valid_id])
        m_run.assert_called_once()
        cmd = m_run.call_args[0][0]
        self.assertEqual(cmd, ["/fake/agy", "conversations", "clean", "--yes", valid_id])

    def test_delete_agy_conversations_handles_missing_binary(self):
        gem = importlib.import_module("aigc.adapters.gemini")
        valid_id = "1ded3ac9-6f03-4449-9d24-10691495a155"
        out = gem.delete_agy_conversations([valid_id], binp=None)
        self.assertFalse(out["ok"])
        self.assertEqual(out["attempted"], 1)
        self.assertEqual(out["deleted"], 0)
        self.assertIn("not found", out["error"])


class BatchDeleteHttpE2ETests(_ServerTestBase):
    def _post(self, path, payload):
        return self._api_post(path, payload, token=self.token)

    def _create_thread(self, title_msg, agy_id=None, trace_id=None, upload_name=None):
        config = importlib.import_module("aigc.config")
        chats_mod = importlib.import_module("aigc.storage.chats")
        c = chats_mod.Chat(panel=self.app.chat.panel)
        c.add("user", title_msg)
        meta = {}
        if agy_id:
            meta["cli_session"] = {"cli": "agy", "id": agy_id}
        if trace_id:
            meta["verification"] = {"trace_id": trace_id}
            traces_dir = getattr(config, "TRACES_DIR", config.APP_DIR / "traces")
            traces_dir.mkdir(parents=True, exist_ok=True)
            (traces_dir / f"{trace_id}.json").write_text("{}", encoding="utf-8")
        c.add("gemini", "reply", meta=meta)
        if upload_name:
            up_dir = config.UPLOADS_DIR / c.id
            up_dir.mkdir(parents=True, exist_ok=True)
            (up_dir / upload_name).write_text("payload", encoding="utf-8")
        return c

    def test_single_and_batch_delete_with_uploads_traces_and_cli_cleanup(self):
        config = importlib.import_module("aigc.config")
        app_mod = importlib.import_module("aigc.chat.app")
        gem_mod = importlib.import_module("aigc.adapters.gemini")

        sid1 = "11111111-2222-3333-4444-555555555551"
        sid2 = "11111111-2222-3333-4444-555555555552"
        c1 = self._create_thread("Thread one", agy_id=sid1, trace_id="trace-one", upload_name="a.txt")
        c2 = self._create_thread("Thread two", agy_id=sid2, trace_id="trace-two", upload_name="b.txt")
        c3 = self._create_thread("Thread three")
        self.app.set_current(c1)

        fake_proc = subprocess.CompletedProcess(
            args=["agy"],
            returncode=0,
            stdout="Deleted 2 conversation(s), reclaimed 1.0 MB.\n",
            stderr="",
        )
        with patch.object(app_mod, "resolve_bin", return_value="/fake/agy"), \
             patch.object(gem_mod.subprocess, "run", return_value=fake_proc) as m_run:
            st, _h, body = self._post("/api/chats/delete", {
                "ids": [c1.id, c2.id],
                "delete_cli_sessions": True,
            })

        self.assertEqual(st, 200)
        self.assertTrue(body["ok"])
        self.assertEqual(set(body["deleted"]), {c1.id, c2.id})
        self.assertTrue(body["switched"])
        self.assertEqual(body["current"], c3.id)
        self.assertEqual(body["uploads_removed"], 2)
        self.assertEqual(body["traces_deleted"], 2)
        self.assertFalse((config.CHATS_DIR / f"{c1.id}.json").exists())
        self.assertFalse((config.CHATS_DIR / f"{c2.id}.json").exists())
        self.assertFalse((config.UPLOADS_DIR / c1.id).exists())
        self.assertFalse((config.UPLOADS_DIR / c2.id).exists())
        self.assertFalse((config.TRACES_DIR / "trace-one.json").exists())
        self.assertFalse((config.TRACES_DIR / "trace-two.json").exists())
        self.assertTrue((config.CHATS_DIR / f"{c3.id}.json").exists())
        self.assertTrue(body["cli_cleanup"]["agy"]["ok"])
        self.assertEqual(body["cli_cleanup"]["agy"]["deleted"], 2)
        m_run.assert_called_once()
        self.assertEqual(m_run.call_args[0][0], ["/fake/agy", "conversations", "clean", "--yes", sid1, sid2])

    def test_delete_without_cli_cleanup_does_not_call_agy(self):
        gem_mod = importlib.import_module("aigc.adapters.gemini")
        c1 = self._create_thread("Keep CLI", agy_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        with patch.object(gem_mod.subprocess, "run") as m_run:
            st, _h, body = self._post("/api/chats/delete", {"id": c1.id, "delete_cli_sessions": False})
        self.assertEqual(st, 200)
        self.assertEqual(body["deleted"], [c1.id])
        self.assertFalse(body["cli_cleanup"]["requested"])
        m_run.assert_not_called()

    def test_delete_all_threads_creates_fresh_current_chat(self):
        c_only = self._create_thread("Only thread")
        self.app.set_current(c_only)
        st, _h, body = self._post("/api/chats/delete", {"ids": [c_only.id]})
        self.assertEqual(st, 200)
        self.assertTrue(body["switched"])
        self.assertNotEqual(body["current"], c_only.id)
        self.assertEqual(self.app.chat.id, body["current"])

    def test_rejects_invalid_ids_and_busy_state(self):
        st, _h, _ = self._post("/api/chats/delete", {"ids": ["../escape"]})
        self.assertEqual(st, 400)
        st2, _h, _ = self._post("/api/chats/delete", {"ids": []})
        self.assertEqual(st2, 400)
        c1 = self._create_thread("Busy thread")
        self.app.busy = True
        try:
            st3, _h, _ = self._post("/api/chats/delete", {"ids": [c1.id]})
            self.assertEqual(st3, 409)
        finally:
            self.app.busy = False


if __name__ == "__main__":
    unittest.main()
