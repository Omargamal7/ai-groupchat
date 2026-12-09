"""HTTP E2E, Android integration, launcher compatibility, failure, and concurrency tests."""

import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from tests.fakes import FakeCLISuite, FakeRunners, REPO_ROOT, isolated_env


def _bind_app(gc, app):
    gc.APP = app
    mod_name = getattr(gc.Handler, "__module__", None)
    if mod_name and mod_name in sys.modules and hasattr(sys.modules[mod_name], "APP"):
        sys.modules[mod_name].APP = app


def _free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _find_pids_by_port(port):
    pids = []
    needle_port = str(port).encode("utf-8")
    proc_root = Path("/proc")
    if proc_root.is_dir():
        for p in proc_root.iterdir():
            if not p.name.isdigit():
                continue
            pid = int(p.name)
            if pid == os.getpid():
                continue
            try:
                cmd = (p / "cmdline").read_bytes()
            except OSError:
                continue
            parts = cmd.split(b"\x00")
            if b"groupchat.py" in cmd and b"--port" in parts:
                idx = parts.index(b"--port")
                if idx + 1 < len(parts) and parts[idx + 1] == needle_port:
                    pids.append(pid)
    return pids


class _ServerTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="aigc-e2e-")
        self.tmp_path = Path(self._tmp.name)
        self._ctx = isolated_env(self.tmp_path)
        self.gc = self._ctx.__enter__()
        self.fake_clis = FakeCLISuite(self.tmp_path)

        self.app = self.gc.App()
        self.app.cfg["bins"] = self.fake_clis.bins_cfg()
        self.app.cfg["memo_agent"] = "off"
        self.app.cfg["verify_policy"] = "manual"  # ordinary chat tests isolate generation from review
        self.app.save_cfg()
        _bind_app(self.gc, self.app)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), self.gc.Handler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.token = self.app.cfg["token"]
        self._srv_thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._srv_thread.start()

    def tearDown(self):
        try:
            self.app.close_events()
            self.app.runner.stop_all()
            self.app.bg_runner.stop_all()
        finally:
            self.srv.shutdown()
            self.srv.server_close()
            self._srv_thread.join(timeout=3)
            self._ctx.__exit__(None, None, None)
            self._tmp.cleanup()

    def _raw_req(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=15)
        try:
            hdrs = dict(headers or {})
            if body is not None and "Content-Length" not in hdrs:
                hdrs["Content-Length"] = str(len(body))
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _api_get(self, path, token=None, use_header=True):
        hdrs = {}
        full_path = path
        if token is not None:
            if use_header:
                hdrs["X-Token"] = token
            else:
                sep = "&" if "?" in path else "?"
                full_path = f"{path}{sep}t={token}"
        status, resp_headers, data = self._raw_req("GET", full_path, headers=hdrs)
        parsed = json.loads(data.decode("utf-8")) if "application/json" in resp_headers.get("content-type", "") else data
        return status, resp_headers, parsed

    def _api_post(self, path, payload, token=None, use_header=True):
        raw = json.dumps(payload).encode("utf-8") if not isinstance(payload, (bytes, str)) else (
            payload.encode("utf-8") if isinstance(payload, str) else payload
        )
        hdrs = {"Content-Type": "application/json"}
        full_path = path
        if token is not None:
            if use_header:
                hdrs["X-Token"] = token
            else:
                sep = "&" if "?" in path else "?"
                full_path = f"{path}{sep}t={token}"
        status, resp_headers, data = self._raw_req("POST", full_path, body=raw, headers=hdrs)
        parsed = json.loads(data.decode("utf-8")) if "application/json" in resp_headers.get("content-type", "") else data
        return status, resp_headers, parsed

    def _wait_idle(self, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st, _, data = self._api_get("/api/state?since=0", token=self.token)
            if st == 200 and not data["busy"]:
                return data
            time.sleep(0.03)
        self.fail("Timed out waiting for app to become idle")


class TestAuthAndAndroidContracts(_ServerTestBase):
    def test_index_html_headers_and_android_bridges(self):
        for path in ("/", "/index.html"):
            status, hdrs, data = self._raw_req("GET", path)
            self.assertEqual(status, 200)
            self.assertIn("default-src 'self'", hdrs.get("content-security-policy", ""))
            self.assertEqual(hdrs.get("cache-control"), "no-store")
            self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
            self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
            html = data.decode("utf-8")
            self.assertIn("AIGCApp.turnStarted()", html)
            self.assertIn("window.aigcShared", html)

    def test_auth_required_and_token_mechanisms(self):
        for method, path in (("GET", "/api/state?since=0"), ("GET", "/api/config"), ("POST", "/api/panel")):
            st, _, _ = self._raw_req(method, path, body=b"{}" if method == "POST" else None)
            self.assertEqual(st, 401)

        st_wrong_q, _, _ = self._api_get("/api/state?since=0", token="wrong-token", use_header=False)
        self.assertEqual(st_wrong_q, 401)
        st_wrong_h, _, _ = self._api_get("/api/state?since=0", token="wrong-token", use_header=True)
        self.assertEqual(st_wrong_h, 401)

        st_ok_q, _, body_q = self._api_get("/api/state?since=0", token=self.token, use_header=False)
        self.assertEqual(st_ok_q, 401)

        st_ok_h, _, body_h = self._api_get("/api/state?since=2147483647", token=self.token, use_header=True)
        self.assertEqual(st_ok_h, 200)
        for key in ("busy", "job", "seq", "rev", "chat_id", "title", "messages"):
            self.assertIn(key, body_h)
        self.assertEqual(body_h["messages"], [])

    def test_upload_and_file_retrieval_and_traversal_guard(self):
        png_bytes = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRfake"
        st, _, up = self._raw_req(
            "POST",
            "/api/upload",
            body=png_bytes,
            headers={"X-Token": self.token, "X-Filename": "photo%201.png"},
        )
        self.assertEqual(st, 200)
        meta = json.loads(up.decode("utf-8"))
        self.assertEqual(meta["name"], "photo 1.png")
        self.assertEqual(meta["kind"], "image")
        self.assertEqual(meta["size"], len(png_bytes))

        # Retrieve uploaded image inline
        chat_id = self.app.chat.id
        fst, fhdrs, fdata = self._raw_req(
            "GET",
            f"/api/file?chat={chat_id}&id={meta['id']}",
            headers={"X-Token": self.token},
        )
        self.assertEqual(fst, 200)
        self.assertEqual(fdata, png_bytes)
        self.assertTrue(fhdrs.get("content-disposition", "").startswith("inline;"))

        # Text upload gets attachment disposition
        tst, _, tup = self._raw_req(
            "POST",
            "/api/upload",
            body=b"hello text",
            headers={"X-Token": self.token, "X-Filename": "note.txt"},
        )
        self.assertEqual(tst, 200)
        tmeta = json.loads(tup.decode("utf-8"))
        gfst, gfhdrs, gfdata = self._raw_req(
            "GET",
            f"/api/file?chat={chat_id}&id={tmeta['id']}",
            headers={"X-Token": self.token},
        )
        self.assertEqual(gfst, 200)
        self.assertEqual(gfdata, b"hello text")
        self.assertTrue(gfhdrs.get("content-disposition", "").startswith("attachment;"))

        # Zero-byte upload -> 413
        zst, _, _ = self._raw_req(
            "POST",
            "/api/upload",
            body=b"",
            headers={"X-Token": self.token, "X-Filename": "empty.txt", "Content-Length": "0"},
        )
        self.assertEqual(zst, 413)

        # Oversized Content-Length -> 413 (socket raw header check; server rejects before reading body)
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            req = (
                f"POST /api/upload HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self.port}\r\n"
                f"X-Token: {self.token}\r\n"
                f"X-Filename: huge.bin\r\n"
                f"Content-Length: {self.gc.MAX_UPLOAD + 1}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode("ascii")
            s.sendall(req)
            resp_raw = s.recv(4096).decode("utf-8", errors="replace")
        self.assertTrue(resp_raw.startswith("HTTP/1.0 413") or resp_raw.startswith("HTTP/1.1 413"))

        # Traversal guards on /api/file
        for bad_q in (
            f"/api/file?chat=../evil&id={meta['id']}",
            f"/api/file?chat={chat_id}&id=nonexistent",
        ):
            bst, _, _ = self._api_get(bad_q, token=self.token)
            self.assertEqual(bst, 404)

        # Even if a bad attachment record were stored with .. traversal, attachment_path rejects it -> 404
        self.app.pending_uploads["evil1"] = {
            "id": "evil1", "name": "passwd", "kind": "text", "mime": "text/plain",
            "size": 10, "file": "../../etc/passwd", "chat": chat_id,
        }
        est, _, _ = self._api_get(f"/api/file?chat={chat_id}&id=evil1", token=self.token)
        self.assertEqual(est, 404)


class TestLauncherCompat(unittest.TestCase):
    def test_launch_sh_print_starts_isolated_server_and_cleans_up(self):
        with tempfile.TemporaryDirectory(prefix="aigc-launch-") as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / "data"
            home_dir = tmp_path / "home"
            home_dir.mkdir(parents=True, exist_ok=True)
            fake_clis = FakeCLISuite(tmp_path)
            port = _free_port()
            self.assertNotEqual(port, 8765)
            log_file = tmp_path / "launch.log"

            env = os.environ.copy()
            env["AI_GROUPCHAT_HOME"] = str(data_dir)
            env["HOME"] = str(home_dir)
            env["GC_PORT"] = str(port)
            env["GC_LOG"] = str(log_file)
            env["GC_DC_LOOP"] = ""
            env["PATH"] = str(fake_clis.bin_dir) + os.pathsep + env.get("PATH", "")

            try:
                def launch():
                    return subprocess.run(
                        ["bash", str(REPO_ROOT / "launch.sh"), "--print"],
                        cwd=str(REPO_ROOT),
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=40,
                    )

                with ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(launch)
                    second = pool.submit(launch)
                    launches = (first.result(), second.result())

                for proc in launches:
                    self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                    self.assertRegex(proc.stdout.strip(), rf"^http://127\.0\.0\.1:{port}/\?t=[A-Za-z0-9_-]+$")
                self.assertEqual(launches[0].stdout, launches[1].stdout)
                startup_messages = sum(proc.stderr.count("server down, starting it") for proc in launches)
                self.assertEqual(startup_messages, 1)
                tok = urlparse(launches[0].stdout.strip()).query.split("=", 1)[1]
                self.assertNotIn(tok, log_file.read_text())
                self.assertEqual(log_file.stat().st_mode & 0o777, 0o600)

                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    conn.request("GET", "/api/state?since=0", headers={"X-Token": tok})
                    resp = conn.getresponse()
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    self.assertIn("chat_id", body)
                finally:
                    conn.close()
            finally:
                pids = _find_pids_by_port(port)
                for pid in pids:
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except OSError:
                        pass
                deadline = time.time() + 5.0
                while time.time() < deadline and _find_pids_by_port(port):
                    time.sleep(0.05)
                for pid in _find_pids_by_port(port):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass


class TestHttpHappyPaths(_ServerTestBase):
    def test_send_targeted_pass_discuss_summary_retry_and_export(self):
        self.fake_clis.set_scenario("gpt", {"mode": "ok", "text": "GPT initial point"})
        self.fake_clis.set_scenario("gemini", {"mode": "ok", "text": "Gemini reply"})
        self.fake_clis.set_scenario("claude", {"mode": "ok", "text": "Claude reply", "model_used": "claude-opus-5-5"})

        # 1. Send message to all 3 AIs using real fake CLIs
        st, _, res = self._api_post("/api/send", {"text": "Hello team"}, token=self.token)
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"])
        state = self._wait_idle()
        roles = [(m["role"], m["kind"], m["text"]) for m in state["messages"]]
        self.assertEqual(roles, [
            ("user", "msg", "Hello team"),
            ("gpt", "msg", "GPT initial point"),
            ("gemini", "msg", "Gemini reply"),
            ("claude", "msg", "Claude reply"),
        ])
        claude_msg = state["messages"][3]
        self.assertEqual(claude_msg["meta"].get("model"), "claude-opus-5-5")

        # 2. Targeted @claude with PASS
        self.fake_clis.clear_calls()
        self.fake_clis.set_scenario("claude", {"mode": "pass"})
        st, _, _ = self._api_post("/api/send", {"text": "@claude anything else?"}, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle()
        self.assertEqual(state["messages"][-1]["role"], "claude")
        self.assertEqual(state["messages"][-1]["kind"], "pass")
        calls = self.fake_clis.read_calls()
        self.assertEqual([c["aid"] for c in calls], ["claude"])

        # 3. Discuss: everyone passes on round 1 -> early termination note
        for aid in ("gpt", "gemini", "claude"):
            self.fake_clis.set_scenario(aid, {"mode": "pass"})
        st, _, _ = self._api_post("/api/discuss", {"rounds": 3}, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle()
        self.assertEqual(state["messages"][-1]["kind"], "system")
        self.assertIn("everyone passed", state["messages"][-1]["text"])

        # 4. Summary
        self.fake_clis.set_scenario("claude", {"mode": "ok", "text": "**Agree**: Yes\n**Differ**: None\n**Answer**: Done"})
        st, _, _ = self._api_post("/api/summary", {"aid": "claude"}, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle()
        sum_msg = state["messages"][-1]
        self.assertEqual(sum_msg["kind"], "summary")
        self.assertIn("**Answer**: Done", sum_msg["text"])

        # 5. Retry GPT message #2
        rev_before = state["rev"]
        self.fake_clis.set_scenario("gpt", {"mode": "ok", "text": "GPT retried point"})
        st, _, _ = self._api_post("/api/retry", {"seq": 2, "model": "gpt-5.4", "effort": "high"}, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle()
        self.assertGreater(state["rev"], rev_before)
        retried = [m for m in state["messages"] if m["seq"] == 2][0]
        self.assertEqual(retried["text"], "GPT retried point")
        self.assertEqual(retried["meta"]["retry"], 1)
        self.assertEqual(len(retried["versions"]), 1)
        self.assertEqual(retried["versions"][0]["text"], "GPT initial point")

        # 6. Export Markdown
        est, ehdrs, edata = self._raw_req("GET", f"/api/export?id={state['chat_id']}", headers={"X-Token": self.token})
        self.assertEqual(est, 200)
        self.assertIn("text/markdown", ehdrs.get("content-type", ""))
        md_text = edata.decode("utf-8")
        self.assertIn("GPT retried point", md_text)
        self.assertIn("summary:", md_text)

    def test_compare_vote_blindtests_panel_brief_config_memory_chats_search(self):
        # Compare + Vote + Blindtests
        self.fake_clis.set_queue("claude", [
            {"mode": "ok", "text": "Variant one answer", "model_used": "claude-sonnet-5-5"},
            {"mode": "ok", "text": "Variant two answer", "model_used": "claude-opus-5-5"},
        ])
        st, _, _ = self._api_post("/api/compare", {
            "text": "Compare models",
            "aid": "claude",
            "a": {"model": "sonnet", "effort": "low"},
            "b": {"model": "opus", "effort": "high"},
        }, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle()
        cmp_msg = state["messages"][-1]
        self.assertEqual(cmp_msg["kind"], "compare")
        self.assertEqual(len(cmp_msg["meta"]["variants"]), 2)

        st, _, vres = self._api_post("/api/vote", {"seq": cmp_msg["seq"], "pick": "1"}, token=self.token)
        self.assertEqual(st, 200)
        self.assertTrue(vres["ok"])

        st, _, bt = self._api_get("/api/blindtests", token=self.token)
        self.assertEqual(st, 200)
        self.assertEqual(len(bt["groups"]), 1)
        self.assertEqual(bt["groups"][0]["tests"], 1)

        # Panel + Brief
        st, _, p_res = self._api_post("/api/panel", {
            "order": ["claude", "gpt", "gemini"],
            "agents": {"gpt": {"mode": "cli", "web": False}},
            "full": False,
        }, token=self.token)
        self.assertEqual(st, 200)
        self.assertEqual(p_res["panel"]["order"], ["claude", "gpt", "gemini"])
        self.assertEqual(p_res["panel"]["agents"]["gpt"]["mode"], "cli")

        st, _, b_res = self._api_post("/api/brief", {"goal": "Ship v1.8", "steering": "Stay concise"}, token=self.token)
        self.assertEqual(st, 200)
        self.assertEqual(b_res, {"goal": "Ship v1.8", "steering": "Stay concise"})
        st_bad_b, _, _ = self._api_post("/api/brief", {"goal": 123}, token=self.token)
        self.assertEqual(st_bad_b, 400)

        # Config
        st, _, cfg_get = self._api_get("/api/config", token=self.token)
        self.assertEqual(st, 200)
        self.assertNotIn("token", cfg_get)
        self.assertEqual(cfg_get["version"], self.gc.VERSION)

        st, _, cfg_post = self._api_post("/api/config", {"user_name": "Tester", "mode": "parallel", "style": "detailed"}, token=self.token)
        self.assertEqual(st, 200)
        self.assertEqual(cfg_post["user_name"], "Tester")
        self.assertEqual(cfg_post["mode"], "parallel")
        self.assertEqual(cfg_post["style"], "detailed")

        # Memory
        st, _, _ = self._api_post("/api/memory", {"text": "## ALWAYS\nRemember Termux"}, token=self.token)
        self.assertEqual(st, 200)
        st, _, mem = self._api_get("/api/memory", token=self.token)
        self.assertEqual(st, 200)
        self.assertIn("Remember Termux", mem["text"])
        st_big_mem, _, _ = self._api_post("/api/memory", {"text": "x" * (self.gc.MEMORY_MAX + 1)}, token=self.token)
        self.assertEqual(st_big_mem, 400)

        # Chats, New, Open, Search
        first_id = state["chat_id"]
        st, _, _ = self._api_post("/api/new", {}, token=self.token)
        self.assertEqual(st, 200)
        new_state = self._wait_idle()
        self.assertNotEqual(new_state["chat_id"], first_id)

        st, _, chats = self._api_get("/api/chats", token=self.token)
        self.assertEqual(st, 200)
        self.assertIn(first_id, [c["id"] for c in chats["chats"]])

        st, _, open_res = self._api_post("/api/open", {"id": first_id}, token=self.token)
        self.assertEqual(st, 200)
        self.assertTrue(open_res["ok"])

        st, _, hits = self._api_get("/api/search?q=Variant%20two", token=self.token)
        self.assertEqual(st, 200)
        self.assertTrue(any(h["chat"] == first_id for h in hits["hits"]))

        # Health & Models
        st, _, _ = self._api_post("/api/health", {}, token=self.token)
        self.assertEqual(st, 200)
        st, _, _ = self._api_post("/api/models/refresh", {}, token=self.token)
        self.assertEqual(st, 200)
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st, _, mods = self._api_get("/api/models", token=self.token)
            if st == 200 and not mods["busy"] and mods["models"]:
                break
            time.sleep(0.03)
        self.assertIn("gpt", mods["models"])
        self.assertEqual(mods["models"]["gpt"]["models"][0]["id"], "gpt-5.4")


class TestFailuresAndConcurrency(_ServerTestBase):
    def test_invalid_attachment_container_returns_bad_request(self):
        for path in ("/api/send", "/api/compare"):
            for attachments in (1, "file", {"file": True}):
                with self.subTest(path=path, attachments=attachments):
                    status, _, _ = self._api_post(
                        path, {"attachments": attachments}, token=self.token,
                    )
                    self.assertEqual(status, 400)

    def test_infinite_numeric_inputs_return_bad_request(self):
        for path, key in (("/api/discuss", "rounds"), ("/api/retry", "seq"), ("/api/vote", "seq")):
            with self.subTest(path=path):
                status, _, _ = self._raw_req(
                    "POST", path, body=('{"' + key + '":1e999}').encode("ascii"),
                    headers={"X-Token": self.token},
                )
                self.assertEqual(status, 400)

    def test_truncated_bodies_are_rejected(self):
        for path, body in (("/api/upload", b"partial file"), ("/api/stop", b"{}")):
            with self.subTest(path=path):
                with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                    request = (
                        f"POST {path} HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{self.port}\r\n"
                        f"X-Token: {self.token}\r\n"
                        f"Content-Length: {len(body) + 1}\r\n\r\n"
                    ).encode("ascii")
                    sock.sendall(request + body)
                    sock.shutdown(socket.SHUT_WR)
                    with sock.makefile("rb") as response:
                        self.assertTrue(response.readline().startswith(b"HTTP/1.0 400 "))
        self.assertFalse(self.app.pending_uploads)

    def test_malformed_json_and_missing_attachment(self):
        st, _, body = self._api_post("/api/send", "{not valid json", token=self.token)
        self.assertEqual(st, 400)
        self.assertIn("error", body)

        st, _, body = self._api_post("/api/send", {"text": "hi", "attachments": ["missing-id"]}, token=self.token)
        self.assertEqual(st, 409)
        self.assertIn("attachment", body["error"].lower())

    def test_unavailable_provider_malformed_cli_nonzero_and_auth_errors(self):
        # Unavailable claude binary + malformed gpt + auth_error gemini
        self.app.cfg["bins"]["claude"] = str(self.tmp_path / "nonexistent-claude-bin")
        self.app.save_cfg()
        self.fake_clis.set_scenario("gpt", {"mode": "malformed_only", "rc": 0})
        self.fake_clis.set_scenario("gemini", {"mode": "auth_error"})

        st, _, _ = self._api_post("/api/send", {"text": "Test failures"}, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle()
        by_role = {m["role"]: m for m in state["messages"] if m["role"] != "user"}
        self.assertEqual(by_role["claude"]["kind"], "error")
        self.assertIn("not found", by_role["claude"]["text"])
        self.assertEqual(by_role["gpt"]["kind"], "error")
        self.assertEqual(by_role["gemini"]["kind"], "error")
        self.assertIn("Sign in once", by_role["gemini"]["text"])

        # Mixed malformed lines + valid JSON still succeeds
        self.fake_clis.set_scenario("gpt", {"mode": "malformed_mixed", "text": "Recovered GPT output"})
        self.fake_clis.set_scenario("gemini", {"mode": "nonzero", "rc": 3, "stderr": "Boom gemini\n"})
        st, _, _ = self._api_post("/api/send", {"text": "@gpt @gemini retry"}, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle()
        last_two = state["messages"][-2:]
        self.assertEqual(last_two[0]["role"], "gpt")
        self.assertEqual(last_two[0]["kind"], "msg")
        self.assertEqual(last_two[0]["text"], "Recovered GPT output")
        self.assertEqual(last_two[1]["role"], "gemini")
        self.assertEqual(last_two[1]["kind"], "error")
        self.assertIn("Boom gemini", last_two[1]["text"])

    def test_gemini_safety_guard_aborts(self):
        self.fake_clis.set_queue("gemini", [
            {"mode": "gemini_wrong_agent", "actual_agent": "evil-default"},
            {"mode": "gemini_disallowed_tool", "tool": "write_to_file"},
        ])
        st, _, _ = self._api_post("/api/send", {"text": "@gemini check 1"}, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle()
        self.assertEqual(state["messages"][-1]["kind"], "error")
        self.assertIn("stopped for safety", state["messages"][-1]["text"])

        st, _, _ = self._api_post("/api/send", {"text": "@gemini check 2"}, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle()
        self.assertEqual(state["messages"][-1]["kind"], "error")
        self.assertIn("write_to_file", state["messages"][-1]["text"])
        self.assertIn("stopped for safety", state["messages"][-1]["text"])

    def test_provider_timeout(self):
        self.app.cfg["timeout_sec"] = 1
        self.fake_clis.set_scenario("claude", {"mode": "timeout", "sleep_sec": 10.0})
        st, _, _ = self._api_post("/api/send", {"text": "@claude slow"}, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle(timeout=10.0)
        err_msg = state["messages"][-1]
        self.assertEqual(err_msg["role"], "claude")
        self.assertEqual(err_msg["kind"], "error")
        self.assertIn("Timed out", err_msg["text"])

    def test_mid_stream_cancellation_preserves_partial_and_adds_stopped_note(self):
        ready_file = self.tmp_path / "stream.ready"
        self.fake_clis.set_scenario("claude", {
            "mode": "stream_then_wait",
            "partial": "Halfway streamed answer",
            "ready_file": str(ready_file),
            "sleep_sec": 15.0,
        })
        st, _, _ = self._api_post("/api/send", {"text": "@claude stream long"}, token=self.token)
        self.assertEqual(st, 200)

        deadline = time.time() + 5.0
        while time.time() < deadline and not ready_file.exists():
            time.sleep(0.02)
        self.assertTrue(ready_file.exists(), "Fake claude did not start streaming")

        # Give Draft thread a tiny moment to read stdout line and populate app.drafts
        draft_deadline = time.time() + 3.0
        while time.time() < draft_deadline:
            _, _, cur = self._api_get("/api/state?since=0", token=self.token)
            if cur["drafts"].get("claude", {}).get("text"):
                break
            time.sleep(0.02)

        st, _, stop_res = self._api_post("/api/stop", {}, token=self.token)
        self.assertEqual(st, 200)
        self.assertTrue(stop_res["ok"])

        state = self._wait_idle(timeout=8.0)
        self.assertEqual(state["messages"][-2]["role"], "claude")
        self.assertEqual(state["messages"][-2]["kind"], "msg")
        self.assertEqual(state["messages"][-2]["text"], "Halfway streamed answer")
        self.assertTrue(state["messages"][-2]["meta"].get("stopped"))
        self.assertEqual(state["messages"][-1]["kind"], "system")
        self.assertEqual(state["messages"][-1]["text"], "Stopped.")

    def test_concurrent_send_returns_409_without_corrupting_state(self):
        started = threading.Event()
        release = threading.Event()
        fakes = FakeRunners()
        fakes.set_blocking("claude", "Working...", started, release, final_text="Complete")

        with fakes.patched(self.gc):
            barrier = threading.Barrier(2)
            results = []
            lock = threading.Lock()

            def fire(txt):
                barrier.wait(timeout=5)
                st, _, body = self._api_post("/api/send", {"text": f"@claude {txt}"}, token=self.token)
                with lock:
                    results.append((st, body))

            t1 = threading.Thread(target=fire, args=("first",))
            t2 = threading.Thread(target=fire, args=("second",))
            t1.start()
            t2.start()
            self.assertTrue(started.wait(timeout=5), "First concurrent turn never entered runner")
            t1.join(timeout=5)
            t2.join(timeout=5)
            release.set()

            state = self._wait_idle(timeout=5.0)

        statuses = sorted(r[0] for r in results)
        self.assertEqual(statuses, [200, 409])
        rejected = [r[1] for r in results if r[0] == 409][0]
        self.assertIn("still replying", rejected["error"])
        seqs = [m["seq"] for m in state["messages"]]
        self.assertEqual(seqs, [1, 2])
        self.assertEqual(state["messages"][1]["role"], "claude")
        self.assertIn("Complete", state["messages"][1]["text"])


class TestV18VerificationAndApi(_ServerTestBase):
    def test_verify_ui_controls_and_xss_safe_rendering(self):
        _, _, data = self._raw_req("GET", "/index.html")
        html = data.decode("utf-8")
        for needle in ('id="verifyBtn"', 'id="verifyArrow"', 'id="verifyMenu"', "/api/verify", "/api/verify/feedback", "renderVerification"):
            self.assertIn(needle, html)

        # Ensure renderVerification and loadExperienceStats do not use innerHTML anywhere in their bodies
        m = re.search(r"function renderVerification\(v\)\{(.*?)^function ", html, re.S | re.M)
        self.assertIsNotNone(m, "renderVerification function not found in index.html")
        self.assertNotIn("innerHTML", m.group(1))
        self.assertIn("textContent", m.group(1))

        m_exp = re.search(r"async function loadExperienceStats\(\)\{(.*?)^function ", html, re.S | re.M)
        self.assertIsNotNone(m_exp, "loadExperienceStats function not found in index.html")
        self.assertNotIn("innerHTML", m_exp.group(1))
        self.assertIn("textContent", m_exp.group(1))

    def test_verify_feedback_experience_and_traces_endpoints(self):
        # 1. Create a user + GPT message using FakeCLISuite
        secret_tok = "sk-secret-token-1234567890abcdef"
        raw_draft = "Here is a verified answer.\n```python\nprint('ok')\n```"
        self.fake_clis.set_scenario("gpt", {"mode": "ok", "text": raw_draft})
        st, _, _ = self._api_post("/api/send", {"text": f"@gpt Review this with {secret_tok}"}, token=self.token)
        self.assertEqual(st, 200)
        state = self._wait_idle()
        user_seq = state["messages"][0]["seq"]
        gpt_seq = state["messages"][-1]["seq"]
        rev_before = state["rev"]

        # 2. Input validation on /api/verify
        st, _, _ = self._api_post("/api/verify", {"seq": "bad"}, token=self.token)
        self.assertEqual(st, 400)
        st, _, _ = self._api_post("/api/verify", {"seq": 9999}, token=self.token)
        self.assertEqual(st, 404)
        st, _, _ = self._api_post("/api/verify", {"seq": user_seq}, token=self.token)
        self.assertEqual(st, 400)
        st, _, _ = self._api_post("/api/verify", {"seq": gpt_seq, "reviewer": "unknown"}, token=self.token)
        self.assertEqual(st, 400)
        st, _, _ = self._api_post("/api/verify", {"seq": gpt_seq, "reviewer": "gpt"}, token=self.token)
        self.assertEqual(st, 400)

        # 3. Explicit Verify with independent reviewer (claude != gpt)
        fakes = FakeRunners()

        def claude_review(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            combined = f"{rules}\n{convo}"
            m = re.search(r'"artifact_manifest_sha256"\s*:\s*"([0-9a-f]{64})"', combined)
            if not m:
                m = re.search(r"\b([0-9a-f]{64})\b", combined)
            manifest_sha = m.group(1) if m else ("0" * 64)
            verdict = {
                "schema_version": 1,
                "artifact_manifest_sha256": manifest_sha,
                "verdict": "approve",
                "findings": [],
                "checks": ["Verified balanced code fences and correctness"],
            }
            txt = json.dumps(verdict)
            draft.append(txt)
            return {"ok": True, "text": txt, "meta": {"model": "claude-sonnet-5-5"}}

        fakes.set_sequence("claude", [claude_review])
        with fakes.patched(self.gc):
            st, _, vres = self._api_post("/api/verify", {"seq": gpt_seq, "reviewer": "claude"}, token=self.token)

        self.assertEqual(st, 200, msg=f"Unexpected /api/verify response: {vres}")
        self.assertTrue(vres["ok"])
        self.assertTrue(vres["trace_id"])
        self.assertEqual(vres["reviewer"], "claude")
        self.assertNotEqual(vres["reviewer"], vres["worker"])
        self.assertTrue(vres["deterministic"]["passed"])
        self.assertEqual(vres["review"]["verdict"], "approve")
        self.assertEqual(vres["review"]["artifact_manifest_sha256"], vres["manifest_sha256"])

        # Message metadata and rev updated in state
        _, _, st_after = self._api_get("/api/state?since=0", token=self.token)
        self.assertGreater(st_after["rev"], rev_before)
        vmeta = st_after["messages"][-1]["meta"]["verification"]
        self.assertEqual(vmeta["trace_id"], vres["trace_id"])
        self.assertEqual(vmeta["reviewer"], "claude")

        # 4. Feedback endpoint
        st, _, _ = self._api_post("/api/verify/feedback", {"trace_id": vres["trace_id"], "feedback": "invalid"}, token=self.token)
        self.assertEqual(st, 400)
        st, _, _ = self._api_post("/api/verify/feedback", {"trace_id": "missing-trace-xyz", "feedback": "up"}, token=self.token)
        self.assertEqual(st, 404)
        st, _, fbres = self._api_post("/api/verify/feedback", {"trace_id": vres["trace_id"], "feedback": "up"}, token=self.token)
        self.assertEqual(st, 200)
        self.assertTrue(fbres["ok"])

        # 5. Experience & Traces endpoints
        st, _, exp_res = self._api_get("/api/experience", token=self.token)
        self.assertEqual(st, 200)
        self.assertIsInstance(exp_res, dict)
        self.assertGreaterEqual(exp_res.get("total", 0), 1)
        self.assertIn("candidates", exp_res)

        st, _, traces_res = self._api_get("/api/traces", token=self.token)
        self.assertEqual(st, 200)
        self.assertTrue(any(t.get("trace_id") == vres["trace_id"] for t in traces_res["traces"]))

        st, _, _ = self._api_get("/api/trace", token=self.token)
        self.assertEqual(st, 400)
        st, _, _ = self._api_get("/api/trace?id=does-not-exist", token=self.token)
        self.assertEqual(st, 404)

        st, _, tr_res = self._api_get(f"/api/trace?id={vres['trace_id']}", token=self.token)
        self.assertEqual(st, 200)
        serialized = json.dumps(tr_res)
        self.assertNotIn(secret_tok, serialized)
        self.assertNotIn(raw_draft, serialized)

        # 6. Reject boolean seq on /api/verify
        st, _, _ = self._api_post("/api/verify", {"seq": True}, token=self.token)
        self.assertEqual(st, 400)

        # 7. groupchat.py facade exports both v1.7 symbols and new v1.8 config symbols
        for sym in ("EXPERIENCE_PATH", "TRACES_DIR", "VERIFY_POLICIES", "is_orchestration_enabled"):
            self.assertTrue(hasattr(self.gc, sym), f"Missing groupchat export: {sym}")
            self.assertIn(sym, self.gc.__all__)
        self.assertGreaterEqual(len(self.gc.__all__), 107)

    def test_verify_policy_always_auto_verifies_chat_turn(self):
        st, _, cfg_res = self._api_post("/api/config", {"verify_policy": "always"}, token=self.token)
        self.assertEqual(st, 200)
        self.assertEqual(cfg_res["verify_policy"], "always")

        fakes = FakeRunners()
        fakes.set_reply("gpt", "Here is the verified reply.", meta={"model": "gpt-5.4"})

        def reviewer_fn(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            combined = f"{rules}\n{convo}"
            m = re.search(r'"artifact_manifest_sha256"\s*:\s*"([0-9a-f]{64})"', combined)
            mhash = m.group(1) if m else ("0" * 64)
            verdict = {
                "schema_version": 1,
                "artifact_manifest_sha256": mhash,
                "verdict": "approve",
                "findings": [],
                "checks": ["Auto-verified under always policy"],
            }
            txt = json.dumps(verdict)
            draft.append(txt)
            return {"ok": True, "text": txt, "meta": {"model": "claude-sonnet-5-5"}}

        fakes.set_sequence("claude", [reviewer_fn])
        fakes.set_sequence("gemini", [reviewer_fn])
        with fakes.patched(self.gc):
            st, _, _ = self._api_post("/api/send", {"text": "@gpt Answer clearly"}, token=self.token)
            self.assertEqual(st, 200)
            state = self._wait_idle()

        gpt_msg = [m for m in state["messages"] if m["role"] == "gpt"][-1]
        vmeta = (gpt_msg.get("meta") or {}).get("verification")
        self.assertIsInstance(vmeta, dict)
        self.assertEqual(vmeta["status"], "delivered")
        self.assertEqual(vmeta["review"]["verdict"], "approve")
        self.assertNotEqual(vmeta["reviewer"], "gpt")

    def test_domain_checks_are_opt_in_via_config(self):
        broken = "Here is the script.\n```python\ndef f(:\n    pass\n```"
        self.fake_clis.set_scenario("gpt", {"mode": "ok", "text": broken})

        # Off by default: config exposes an empty list, unknown/duplicate names are dropped on write.
        _, _, cfg_res = self._api_get("/api/config", token=self.token)
        self.assertEqual(cfg_res["domain_checks"], [])
        st, _, cfg_res = self._api_post(
            "/api/config", {"domain_checks": ["py_compile", "bogus", "PY_COMPILE"]}, token=self.token
        )
        self.assertEqual(st, 200)
        self.assertEqual(cfg_res["domain_checks"], ["py_compile"])
        self.assertEqual(self.app.cfg["domain_checks"], ["py_compile"])

        st, _, _ = self._api_post("/api/send", {"text": "@gpt Write a script"}, token=self.token)
        self.assertEqual(st, 200)
        gpt_seq = self._wait_idle()["messages"][-1]["seq"]

        fakes = FakeRunners()

        def claude_review(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            m = re.search(r'"artifact_manifest_sha256"\s*:\s*"([0-9a-f]{64})"', f"{rules}\n{convo}")
            txt = json.dumps(
                {
                    "schema_version": 1,
                    "artifact_manifest_sha256": m.group(1) if m else "0" * 64,
                    "verdict": "approve",
                    "findings": [],
                    "checks": ["looked at it"],
                }
            )
            draft.append(txt)
            return {"ok": True, "text": txt, "meta": {"model": "claude-sonnet-5-5"}}

        def verify():
            fakes.set_sequence("claude", [claude_review])
            with fakes.patched(self.gc):
                st, _, res = self._api_post("/api/verify", {"seq": gpt_seq, "reviewer": "claude"}, token=self.token)
            self.assertEqual(st, 200, msg=f"Unexpected /api/verify response: {res}")
            return res

        enabled = verify()["deterministic"]
        names = [c["name"] for c in enabled["checks"]]
        self.assertIn("py_compile", names)
        self.assertFalse(enabled["passed"])
        self.assertIn("py_compile", enabled["summary"])

        # Switching it off restores the four default checks, and the same reply passes them.
        st, _, cfg_res = self._api_post("/api/config", {"domain_checks": []}, token=self.token)
        self.assertEqual(cfg_res["domain_checks"], [])
        disabled = verify()["deterministic"]
        self.assertEqual(
            [c["name"] for c in disabled["checks"]],
            ["non_empty", "not_pass", "max_length", "balanced_code_fences"],
        )
        self.assertTrue(disabled["passed"])


class TestUiQuickWins(_ServerTestBase):
    def test_draft_hooks(self):
        _, _, data = self._raw_req("GET", "/index.html")
        html = data.decode("utf-8")
        self.assertIn('ta.addEventListener("input", saveDraft)', html)
        self.assertIn('localStorage.getItem("gc_draft")', html)
        m = re.search(r"function clearComposer\(\)\{(.*?)^\}", html, re.S | re.M)
        self.assertIsNotNone(m)
        self.assertIn("saveDraft()", m.group(1))

    def test_code_copy_hooks(self):
        _, _, data = self._raw_req("GET", "/index.html")
        html = data.decode("utf-8")
        self.assertIn('<button class="mini cpy" type="button">Copy</button><pre><code>', html)
        self.assertIn('navigator.clipboard.writeText', html)

    def test_android_back_hooks(self):
        _, _, data = self._raw_req("GET", "/index.html")
        html = data.decode("utf-8")
        self.assertIn('addEventListener("popstate", onBack)', html)
        self.assertIn("history.pushState({gcOverlay: 1}", html)


class TestMemoryProposalsApi(_ServerTestBase):
    QUOTE = "The command does not quote the file path, so paths with spaces break."
    CITE = "The reply cites a documentation page that does not exist."

    def _verified_reply(self, n, issue):
        """One GPT reply, verified by Claude, which escalates with `issue`. Returns the trace id."""
        def review(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            combined = f"{rules}\n{convo}"
            m = re.search(r'"artifact_manifest_sha256"\s*:\s*"([0-9a-f]{64})"', combined) or re.search(
                r"\b([0-9a-f]{64})\b", combined)
            txt = json.dumps({
                "schema_version": 1,
                "artifact_manifest_sha256": m.group(1) if m else "0" * 64,
                "verdict": "escalate",
                "findings": [{"severity": "blocking", "location": f"step {n}", "issue": issue, "fix": "Quote it."}],
                "checks": ["Read the command"],
            })
            draft.append(txt)
            return {"ok": True, "text": txt, "meta": {"model": "claude-sonnet-5-5"}}

        self.fake_clis.set_scenario("gpt", {"mode": "ok", "text": f"Run: cat my notes {n}.txt"})
        st, _, _ = self._api_post("/api/send", {"text": f"@gpt how do I print notes {n}?"}, token=self.token)
        self.assertEqual(st, 200)
        seq = self._wait_idle()["messages"][-1]["seq"]
        fakes = FakeRunners()
        fakes.set_sequence("claude", [review])
        with fakes.patched(self.gc):
            st, _, vres = self._api_post("/api/verify", {"seq": seq, "reviewer": "claude"}, token=self.token)
        self.assertEqual(st, 200, msg=f"Unexpected /api/verify response: {vres}")
        self.assertEqual(vres["status"], "escalated")
        return vres["trace_id"]

    def _proposals(self):
        st, _, res = self._api_get("/api/memory/proposals", token=self.token)
        self.assertEqual(st, 200)
        return res["proposals"]

    def _decide(self, body):
        return self._api_post("/api/memory/proposals", body, token=self.token)

    def test_ui_lists_suggestions_without_innerhtml(self):
        _, _, data = self._raw_req("GET", "/index.html")
        html = data.decode("utf-8")
        for needle in ('id="memProps"', "/api/memory/proposals", "decideMemProposal", "MEM_LOADED"):
            self.assertIn(needle, html)
        m = re.search(r"async function loadMemProposals\(\)\{(.*?)^(?:async )?function ", html, re.S | re.M)
        self.assertIsNotNone(m, "loadMemProposals function not found in index.html")
        self.assertNotIn("innerHTML", m.group(1))
        self.assertIn("textContent", m.group(1))

    def test_listing_on_a_fresh_home_writes_nothing(self):
        before = sorted(str(p) for p in self.gc.APP_DIR.rglob("*"))
        self.assertEqual(self._proposals(), [])
        self.assertEqual(sorted(str(p) for p in self.gc.APP_DIR.rglob("*")), before)
        st, _, _ = self._api_get("/api/memory/proposals")
        self.assertEqual(st, 401)
        st, _, _ = self._api_post("/api/memory/proposals", {"id": "x", "action": "reject"})
        self.assertEqual(st, 401)

    def test_suggestions_from_rated_verifications_accept_and_reject(self):
        quote = [self._verified_reply(1, self.QUOTE), self._verified_reply(2, self.QUOTE)]
        self.assertEqual(self._proposals(), [], "recurring, but nobody marked a review helpful yet")
        st, _, _ = self._api_post("/api/verify/feedback", {"trace_id": quote[0], "feedback": "up"}, token=self.token)
        self.assertEqual(st, 200)
        [p] = self._proposals()
        self.assertEqual(p["kind"], "confirmed_issue")
        self.assertEqual(sorted(p["evidence"]["trace_ids"]), sorted(quote))
        self.assertEqual(p["evidence"]["helpful"], 1)

        for body in ({}, {"id": p["id"]}, {"id": p["id"], "action": "maybe"},
                     {"id": p["id"], "action": "accept", "text": 5}, {"id": p["id"], "action": "accept", "text": " "}):
            st, _, _ = self._decide(body)
            self.assertEqual(st, 400, body)
        st, _, _ = self._decide({"id": "nope", "action": "accept"})
        self.assertEqual(st, 404)

        # Accepted with an edit; it lands under ALWAYS even though KIDS is the last section.
        self._api_post("/api/memory", {"text": "## ALWAYS\nI use Termux.\n\n## KIDS\nKid notes.\n"}, token=self.token)
        st, _, acc = self._decide({"id": p["id"], "action": "accept", "text": "Quote file paths in shell commands."})
        self.assertEqual(st, 200, acc)
        st, _, mem = self._api_get("/api/memory", token=self.token)
        always, kids = self.gc.split_memory(mem["text"])
        self.assertIn("- Quote file paths in shell commands.", always)
        self.assertEqual(kids, "Kid notes.")
        self.assertIn("Quote file paths in shell commands.", self.gc.memory_block(self.app.cfg, [], "Omar"))
        self.assertEqual(self._proposals(), [])
        st, _, _ = self._decide({"id": p["id"], "action": "reject"})
        self.assertEqual(st, 404)

        # Two reviews marked unhelpful for the same flag: offered as a rejected pattern, then dismissed.
        cite = [self._verified_reply(3, self.CITE), self._verified_reply(4, self.CITE)]
        for tid in cite:
            self._api_post("/api/verify/feedback", {"trace_id": tid, "feedback": "down"}, token=self.token)
        [r] = self._proposals()
        self.assertEqual(r["kind"], "rejected_pattern")
        st, _, res = self._decide({"id": r["id"], "action": "reject"})
        self.assertEqual(st, 200, res)
        self.assertEqual(self._proposals(), [])
        st, _, mem_after = self._api_get("/api/memory", token=self.token)
        self.assertEqual(mem_after["text"], mem["text"])


class DiffReviewHttpE2ETests(_ServerTestBase):
    def _make_dirty_repo(self) -> Path:
        repo = self.tmp_path / "sample-repo"
        repo.mkdir()
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True, env=env)
        (repo / "mod.py").write_text("val = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "mod.py"], cwd=str(repo), check=True, capture_output=True, env=env)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, env=env)
        (repo / "mod.py").write_text("val = 2\n", encoding="utf-8")
        return repo

    def test_post_review_diff_succeeds_and_caches(self):
        from aigc.verification.diff_review import capture_diff_snapshot

        repo = self._make_dirty_repo()
        snap = capture_diff_snapshot(repo)
        verdict = json.dumps({
            "schema_version": 1,
            "artifact_manifest_sha256": snap.sha256,
            "verdict": "approve",
            "findings": [],
            "checks": ["checked inline diff"],
        })
        self.fake_clis.set_scenario("claude", {"mode": "ok", "text": verdict})

        st, _, _ = self._api_post(
            "/api/panel",
            {"agents": {"claude": {"model": "sonnet", "effort": "low"}}},
            token=self.token,
        )
        self.assertEqual(st, 200)

        st, _, res = self._api_post(
            "/api/review/diff",
            {"builder": "gpt", "repo_dir": str(repo), "task": "Verify value change"},
            token=self.token,
        )
        self.assertEqual(st, 200, res)
        self.assertTrue(res["ok"])
        self.assertEqual(res["primary_reviewer"], "claude")

        state = self._wait_idle()
        self.assertFalse(state["busy"])
        last = state["messages"][-1]
        self.assertEqual(last["role"], "claude")
        self.assertEqual(last["kind"], "msg")
        dr = last["meta"]["diff_review"]
        self.assertEqual(dr["state"], "completed")
        self.assertFalse(dr["cache_hit"])
        self.assertEqual(dr["verdict"]["verdict"], "approve")

        # Verify hardened Claude flags + model/effort forwarding
        claude_calls = [c for c in self.fake_clis.read_calls() if c.get("aid") == "claude" and "-p" in (c.get("argv") or [])]
        self.assertEqual(len(claude_calls), 1, claude_calls)
        argv = claude_calls[-1]["argv"]
        self.assertIn("--strict-mcp-config", argv)
        self.assertIn("--disable-slash-commands", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertIn("--model", argv)
        self.assertIn("sonnet", argv)
        self.assertIn("--effort", argv)
        self.assertIn("low", argv)

        # Second identical request hits cache without invoking claude again
        st2, _, res2 = self._api_post(
            "/api/review/diff",
            {"builder": "gpt", "repo_dir": str(repo), "task": "Verify value change"},
            token=self.token,
        )
        self.assertEqual(st2, 200, res2)
        state2 = self._wait_idle()
        last2 = state2["messages"][-1]
        self.assertTrue(last2["meta"]["diff_review"]["cache_hit"])
        claude_calls_after = [c for c in self.fake_clis.read_calls() if c.get("aid") == "claude" and "-p" in (c.get("argv") or [])]
        self.assertEqual(len(claude_calls_after), 1)


class PhaseCAppServerHttpE2ETests(_ServerTestBase):
    def _make_clean_repo(self, name="aw-repo") -> Path:
        repo = self.tmp_path / name
        repo.mkdir()
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True, env=env)
        (repo / "mod.py").write_text("val = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "mod.py"], cwd=str(repo), check=True, capture_output=True, env=env)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, env=env)
        return repo

    def test_chat_load_backward_compatible_without_team_board_or_patches(self):
        import importlib

        cfg_mod = importlib.import_module("aigc.config")
        chats_mod = importlib.import_module("aigc.storage.chats")
        legacy_id = "20250101-000000-legacy"
        legacy_path = cfg_mod.CHATS_DIR / f"{legacy_id}.json"
        legacy_path.write_text(json.dumps({
            "id": legacy_id,
            "title": "Legacy thread",
            "created": 1700000000.0,
            "seq": 1,
            "messages": [{"seq": 1, "role": "user", "kind": "msg", "text": "Legacy hello"}],
        }), encoding="utf-8")
        loaded = chats_mod.Chat.load(legacy_id)
        self.assertIsNotNone(loaded)
        self.assertIsNone(loaded.team_board)
        self.assertEqual(loaded.patches, [])

    def test_team_board_pause_ask_user_question_and_resume_endpoint(self):
        import importlib

        chats_mod = importlib.import_module("aigc.storage.chats")

        # Unauthenticated board endpoints rejected
        st_unauth, _, _ = self._api_get("/api/team/board")
        self.assertEqual(st_unauth, 401)
        st_unauth_p, _, _ = self._api_post("/api/team/board/answer", {"task_id": "t1", "answer": "yes"})
        self.assertEqual(st_unauth_p, 401)

        # Configure team conversation: gpt orchestrator/coordinator, claude + gemini executors
        st_panel, _, _ = self._api_post("/api/panel", {
            "conversation_mode": "team",
            "participants": ["gpt", "claude", "gemini"],
            "leader": "gpt",
            "team": {
                "orchestrator": "gpt",
                "coordinator": "gpt",
                "executors": ["claude", "gemini"],
                "verifier": "",
                "policy": "always",
            },
        }, token=self.token)
        self.assertEqual(st_panel, 200)

        st_init, _, init_board = self._api_get("/api/team/board", token=self.token)
        self.assertEqual(st_init, 200)
        self.assertIsNone(init_board["board"])

        claude_runs = []
        gemini_prompts = []
        fakes = FakeRunners()

        def gpt_orch(_runner, _binp, _sel, _cwd, _rules, convo, _timeout, _draft, _att):
            if '"allowed_executors"' in convo:
                plan = {
                    "action": "delegate",
                    "tasks": [
                        {"id": "t1", "title": "Inspect code", "desc": "Inspect codebase", "depends_on": []},
                        {"id": "t2", "title": "Deploy plan", "desc": "Prepare release", "depends_on": ["t1"]},
                    ],
                    "assignments": [
                        {"task": "t1", "agent": "claude"},
                        {"task": "t2", "agent": "gemini"},
                    ],
                }
                return {"ok": True, "text": json.dumps(plan)}
            return {"ok": True, "text": "Final synthesized release plan for release-v2."}

        def claude_exec(_runner, _binp, _sel, _cwd, _rules, convo, _timeout, _draft, _att):
            claude_runs.append(convo)
            return {"ok": True, "text": "Inspection passed cleanly."}

        def gemini_exec(_runner, _binp, _sel, _cwd, _rules, convo, _timeout, _draft, _att):
            gemini_prompts.append(convo)
            if "User answer (t2)" not in convo:
                return {"ok": True, "text": "ASK_USER_QUESTION: Which target branch should I use?"}
            return {"ok": True, "text": "Prepared release for branch release-v2."}

        fakes.set_sequence("gpt", [gpt_orch, gpt_orch])
        fakes.set_sequence("claude", [claude_exec])
        fakes.set_sequence("gemini", [gemini_exec, gemini_exec])

        with fakes.patched(self.gc):
            st_send, _, _ = self._api_post("/api/send", {"text": "Ship release"}, token=self.token)
            self.assertEqual(st_send, 200)
            state_paused = self._wait_idle(timeout=10.0)

            # Board is paused waiting for user input and persisted in both /api/team/board, /api/state, and disk
            st_b, _, b_res = self._api_get("/api/team/board", token=self.token)
            self.assertEqual(st_b, 200)
            board = b_res["board"]
            self.assertIsInstance(board, dict)
            self.assertEqual(board["status"], "waiting_user")
            self.assertEqual(board["pending_question"], {
                "task_id": "t2",
                "agent": "gemini",
                "question": "Which target branch should I use?",
            })
            self.assertEqual(state_paused["team_board"]["status"], "waiting_user")
            self.assertIn("Which target branch should I use?", state_paused["messages"][-1]["text"])
            reloaded = chats_mod.Chat.load(state_paused["chat_id"])
            self.assertEqual(reloaded.team_board["status"], "waiting_user")

            # Validation errors before valid resume
            st_empty, _, _ = self._api_post("/api/team/board/answer", {"task_id": "t2", "answer": "   "}, token=self.token)
            self.assertEqual(st_empty, 400)
            st_unk, _, _ = self._api_post("/api/team/board/answer", {"task_id": "t99", "answer": "main"}, token=self.token)
            self.assertEqual(st_unk, 400)
            st_wrong_state, _, _ = self._api_post("/api/team/board/answer", {"task_id": "t1", "answer": "main"}, token=self.token)
            self.assertEqual(st_wrong_state, 409)

            # Valid resume -> 202 accepted
            st_ans, _, ans_res = self._api_post(
                "/api/team/board/answer",
                {"task_id": "t2", "answer": "Use release-v2"},
                token=self.token,
            )
            self.assertEqual(st_ans, 202, ans_res)
            self.assertTrue(ans_res["ok"])
            self.assertIsInstance(ans_res["board"], dict)

            state_done = self._wait_idle(timeout=10.0)

        # Already-done task t1 was NOT re-run; t2 got user answer; board completed
        self.assertEqual(len(claude_runs), 1)
        self.assertEqual(len(gemini_prompts), 2)
        self.assertIn("Use release-v2", gemini_prompts[-1])
        self.assertEqual(state_done["team_board"]["status"], "completed")
        self.assertIsNone(state_done["team_board"]["pending_question"])
        self.assertIn("Final synthesized release plan", state_done["messages"][-1]["text"])

        # Answering again after completion fails with 409
        st_after, _, _ = self._api_post(
            "/api/team/board/answer",
            {"task_id": "t2", "answer": "again"},
            token=self.token,
        )
        self.assertEqual(st_after, 409)

    def test_approve_writes_worktree_patch_apply_sha_fail_closed_and_reject(self):
        import importlib

        chats_mod = importlib.import_module("aigc.storage.chats")
        repo = self._make_clean_repo()

        # Invalid access_mode rejected with 400 on both /api/panel and /api/config
        st_bad_p, _, _ = self._api_post("/api/panel", {"access_mode": "root"}, token=self.token)
        self.assertEqual(st_bad_p, 400)
        st_bad_c, _, _ = self._api_post("/api/config", {"access_mode": "root"}, token=self.token)
        self.assertEqual(st_bad_c, 400)

        # Enable approve_writes without implicit full access
        st_pan, _, pan_res = self._api_post(
            "/api/panel",
            {"workdir": str(repo), "access_mode": "approve_writes"},
            token=self.token,
        )
        self.assertEqual(st_pan, 200, pan_res)
        self.assertEqual(pan_res["panel"]["access_mode"], "approve_writes")
        self.assertFalse(pan_res["panel"]["full"])

        seen_cwds = []
        fakes = FakeRunners()

        def gpt_edit_1(_runner, _binp, sel, cwd, _rules, _convo, _timeout, _draft, _att):
            seen_cwds.append(Path(cwd).resolve())
            self.assertEqual(sel.get("access_mode"), "approve_writes")
            (Path(cwd) / "mod.py").write_text("val = 42\n", encoding="utf-8")
            (Path(cwd) / "added.txt").write_text("hello patch\n", encoding="utf-8")
            return {"ok": True, "text": "Proposed update to mod.py and added.txt."}

        def gpt_edit_2(_runner, _binp, _sel, cwd, _rules, _convo, _timeout, _draft, _att):
            seen_cwds.append(Path(cwd).resolve())
            (Path(cwd) / "mod.py").write_text("val = 999\n", encoding="utf-8")
            return {"ok": True, "text": "Proposed risky change."}

        def gpt_noop(_runner, _binp, _sel, cwd, _rules, _convo, _timeout, _draft, _att):
            seen_cwds.append(Path(cwd).resolve())
            return {"ok": True, "text": "No file changes needed."}

        fakes.set_sequence("gpt", [gpt_edit_1, gpt_edit_2, gpt_noop])

        with fakes.patched(self.gc):
            # 1. Turn creates isolated worktree patch; repo stays completely untouched
            st1, _, _ = self._api_post("/api/send", {"text": "@gpt update mod.py"}, token=self.token)
            self.assertEqual(st1, 200)
            state1 = self._wait_idle(timeout=10.0)

            self.assertNotEqual(seen_cwds[0], repo.resolve())
            self.assertEqual((repo / "mod.py").read_text(encoding="utf-8"), "val = 1\n")
            self.assertFalse((repo / "added.txt").exists())

            st_list, _, plist = self._api_get("/api/patches", token=self.token)
            self.assertEqual(st_list, 200)
            self.assertEqual(len(plist["patches"]), 1)
            patch1 = plist["patches"][0]
            self.assertEqual(patch1["status"], "pending_approval")
            self.assertTrue(patch1["can_apply"])
            self.assertEqual(patch1["files_changed"], 2)
            self.assertEqual(len(state1["patches"]), 1)
            gpt_msg = state1["messages"][-1]
            self.assertEqual(gpt_msg["meta"].get("patch_id"), patch1["id"])
            self.assertEqual(gpt_msg.get("patch_id"), patch1["id"])

            # Persisted across Chat.load()
            reloaded = chats_mod.Chat.load(state1["chat_id"])
            self.assertEqual(len(reloaded.patches), 1)
            self.assertEqual(reloaded.patches[0]["id"], patch1["id"])

            # Validation & fail-closed SHA mismatch -> 409, repo untouched
            st_400, _, _ = self._api_post("/api/patches/apply", {"patch_id": patch1["id"]}, token=self.token)
            self.assertEqual(st_400, 400)
            st_404, _, _ = self._api_post("/api/patches/apply", {"patch_id": "missing", "expected_sha256": "a" * 64}, token=self.token)
            self.assertEqual(st_404, 404)
            st_mismatch, _, _ = self._api_post(
                "/api/patches/apply",
                {"patch_id": patch1["id"], "expected_sha256": "0" * 64},
                token=self.token,
            )
            self.assertEqual(st_mismatch, 409)
            self.assertEqual((repo / "mod.py").read_text(encoding="utf-8"), "val = 1\n")
            self.assertFalse((repo / "added.txt").exists())

            # Valid apply -> 200, repo updated, worktree discarded, status == "applied"
            wt1_path = Path(patch1["worktree_dir"])
            self.assertTrue(wt1_path.exists())
            st_ok, _, app_res = self._api_post(
                "/api/patches/apply",
                {"patch_id": patch1["id"], "expected_sha256": patch1["patch_sha256"]},
                token=self.token,
            )
            self.assertEqual(st_ok, 200, app_res)
            self.assertTrue(app_res["ok"])
            self.assertEqual(app_res["patch"]["status"], "applied")
            self.assertFalse(app_res["patch"]["can_apply"])
            self.assertEqual((repo / "mod.py").read_text(encoding="utf-8"), "val = 42\n")
            self.assertEqual((repo / "added.txt").read_text(encoding="utf-8"), "hello patch\n")
            self.assertFalse(wt1_path.exists())

            # Second apply on already-applied patch -> 409
            st_dup, _, _ = self._api_post(
                "/api/patches/apply",
                {"patch_id": patch1["id"], "expected_sha256": patch1["patch_sha256"]},
                token=self.token,
            )
            self.assertEqual(st_dup, 409)

            # 2. Second turn -> Reject discards worktree cleanly without touching repo
            st2, _, _ = self._api_post("/api/send", {"text": "@gpt risky edit"}, token=self.token)
            self.assertEqual(st2, 200)
            self._wait_idle(timeout=10.0)
            _, _, plist2 = self._api_get("/api/patches", token=self.token)
            self.assertEqual(len(plist2["patches"]), 2)
            patch2 = plist2["patches"][-1]
            wt2_path = Path(patch2["worktree_dir"])
            self.assertTrue(wt2_path.exists())

            st_rej_404, _, _ = self._api_post("/api/patches/reject", {"patch_id": "nope"}, token=self.token)
            self.assertEqual(st_rej_404, 404)
            st_rej, _, rej_res = self._api_post("/api/patches/reject", {"patch_id": patch2["id"]}, token=self.token)
            self.assertEqual(st_rej, 200, rej_res)
            self.assertTrue(rej_res["ok"])
            self.assertEqual(rej_res["patch"]["status"], "rejected")
            self.assertFalse(wt2_path.exists())
            self.assertEqual((repo / "mod.py").read_text(encoding="utf-8"), "val = 42\n")

            # 3. Third turn makes zero edits -> no patch added, empty worktree discarded immediately
            st3, _, _ = self._api_post("/api/send", {"text": "@gpt just check"}, token=self.token)
            self.assertEqual(st3, 200)
            self._wait_idle(timeout=10.0)
            _, _, plist3 = self._api_get("/api/patches", token=self.token)
            self.assertEqual(len(plist3["patches"]), 2)
            self.assertFalse(seen_cwds[2].exists())

    def test_sse_events_auth_origin_live_stream_keepalive_and_clean_shutdown(self):
        import importlib

        srv_mod = importlib.import_module("aigc.interfaces.web.server")

        # 1. Missing token -> 401
        st_no_tok, _, _ = self._raw_req("GET", "/api/events")
        self.assertEqual(st_no_tok, 401)

        # 2. Bad Origin -> 403
        st_bad_orig, _, _ = self._raw_req(
            "GET",
            f"/api/events?t={self.token}",
            headers={"Origin": "http://evil.example"},
        )
        self.assertEqual(st_bad_orig, 403)

        def read_sse_event(resp):
            ev_name = ""
            data_lines = []
            while True:
                raw = resp.readline()
                if not raw:
                    return None, None
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    if ev_name or data_lines:
                        return ev_name, "\n".join(data_lines)
                    continue
                if line.startswith(":"):
                    return ":comment", line
                if line.startswith("event:"):
                    ev_name = line.split(":", 1)[1].strip()
                elif line.startswith("data:"):
                    data_lines.append(line.split(":", 1)[1].strip())

        old_keepalive = srv_mod.SSE_KEEPALIVE_SEC
        srv_mod.SSE_KEEPALIVE_SEC = 0.08
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request("GET", f"/api/events?t={self.token}")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertIn("text/event-stream", resp.getheader("Content-Type", ""))
            self.assertEqual(resp.getheader("Cache-Control"), "no-cache")

            # Initial ready event
            ev0, d0 = read_sse_event(resp)
            self.assertEqual(ev0, "ready")
            self.assertEqual(json.loads(d0), {"ok": True})

            # Live published events stream immediately
            self.app.publish_event("board", {"status": "waiting_user"})
            self.app.publish_event("patch", {"patch_id": "p-123", "status": "pending_approval"})

            seen = []
            deadline = time.time() + 3.0
            while len(seen) < 2 and time.time() < deadline:
                ev, data = read_sse_event(resp)
                if ev == ":comment":
                    continue
                self.assertIsNotNone(ev)
                seen.append((ev, json.loads(data)))
            self.assertEqual(seen, [
                ("board", {"status": "waiting_user"}),
                ("patch", {"patch_id": "p-123", "status": "pending_approval"}),
            ])

            # Keepalive comment arrives when idle
            ev_ka, d_ka = read_sse_event(resp)
            self.assertEqual(ev_ka, ":comment")
            self.assertIn("keepalive", d_ka)
        finally:
            conn.close()
            srv_mod.SSE_KEEPALIVE_SEC = old_keepalive

        # Clean disconnect while connected on close_events() (never hangs shutdown)
        conn2 = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn2.request("GET", f"/api/events?t={self.token}")
            resp2 = conn2.getresponse()
            self.assertEqual(resp2.status, 200)
            ev_r, _ = read_sse_event(resp2)
            self.assertEqual(ev_r, "ready")
            t_close = time.monotonic()
            self.app.close_events()
            # Stream terminates cleanly with EOF
            ev_eof, _ = read_sse_event(resp2)
            self.assertIsNone(ev_eof)
            self.assertLess(time.monotonic() - t_close, 2.0)
        finally:
            conn2.close()


if __name__ == "__main__":
    unittest.main()
