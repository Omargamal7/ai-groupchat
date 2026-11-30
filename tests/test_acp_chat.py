"""Exercise the dynamic ACP lineup with real fake ACP subprocesses and HTTP."""
import json
import sys
import time
from pathlib import Path

from tests.test_acp_backend import FAKE_AGENT, pid_gone
from tests.test_http_e2e import _ServerTestBase
from tests.fakes import FakeRunners


class AcpChatTests(_ServerTestBase):
    def setUp(self):
        super().setUp()
        # Import after isolated_env has reloaded app modules.
        from aigc.adapters.registry import AgentProfile, AgentRegistry
        self.log = self.tmp_path / "acp-chat.log"
        self.scenario = self.tmp_path / "acp-chat-scenario.json"
        self.scenario.write_text(json.dumps({"log": str(self.log)}))
        self.profile = AgentProfile("acp-test", "Test ACP", (sys.executable, FAKE_AGENT, str(self.scenario)), "acp", "claude", "chat")
        self.path = self.tmp_path / "agents.json"
        self.path.write_text(json.dumps({"reviewers": {"acp-test": {
            "enabled": True, "chat_enabled": True, "trust_local_mode": True,
            "billing_confirmed": True, "model": "fake-model-1"}}}))
        self.app.agent_registry = AgentRegistry(self.path, profiles=(self.profile,))
        self.app.chat.panel = self.app._normalize_panel(self.app.chat.panel)

    def post(self, path, body):
        return self._api_post(path, body, token=self.token)

    def records(self):
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text().splitlines()]

    def prompts(self):
        return [r["recv"] for r in self.records() if r.get("recv", {}).get("method") == "session/prompt"]

    def enable(self, native=False):
        p = {"acp-test":{"enabled":True}}
        if not native:
            p.update({a: {"enabled":False} for a in ("gpt","gemini","claude")})
        status, _, r = self.post("/api/panel", {"agents":p})
        self.assertEqual(status, 200, r)
        return r["panel"]

    def test_discovery_off_by_default_and_pinned_panel_persists(self):
        self.assertFalse(self.app.chat.panel["agents"]["acp-test"]["enabled"])
        self.assertFalse(self.log.exists())
        p = self.enable()
        self.assertEqual(p["agents"]["acp-test"]["model"], "fake-model-1")
        status, _, r = self.post("/api/panel", {"order":["acp-test","gpt","gemini","claude"],
            "agents":{"acp-test":{"model":"paid-model","effort":"max","mode":"cli","web":True}}})
        self.assertEqual(status,200,r)
        self.assertEqual(r["panel"]["order"][0],"acp-test")
        self.assertEqual(r["panel"]["agents"]["acp-test"],p["agents"]["acp-test"])
        from aigc.storage.chats import Chat
        c = Chat.load(self.app.chat.id)
        self.assertTrue(c.panel["agents"]["acp-test"]["enabled"])
        self.assertEqual(c.panel["order"][0],"acp-test")
        self.app.agent_registry.chat_approved.clear()
        self.app.set_current(c)
        self.assertNotIn("acp-test",c.panel["agents"])

    def test_direct_mention_uses_only_acp_and_retry(self):
        self.enable(native=True)
        self.app.cfg["verify_policy"]="always"
        self.app.cfg["memo_agent"]="claude"
        fakes = FakeRunners()
        with fakes.patched(self.gc):
            status,_,r = self.post("/api/send",{"text":"@acp-test Explain this."})
            self.assertEqual(status,200,r)
            s = self._wait_idle()
            replies = [m for m in s["messages"] if m["role"] not in ("user","system")]
            self.assertEqual([(m["role"],m["text"]) for m in replies],[("acp-test","fake reply")])
            self.assertEqual(replies[0]["meta"]["model"],"fake-model-1")
            self.assertEqual(len(self.prompts()),1)
            status,_,r = self.post("/api/retry",{"seq":replies[0]["seq"]})
            self.assertEqual(status,200,r)
            s=self._wait_idle()
            m = [m for m in s["messages"] if m["role"]=="acp-test"][0]
            self.assertEqual(len(m["versions"]),1)
            self.assertEqual(len(self.prompts()),2)
            self.assertNotIn("verification",m["meta"])
            self.assertFalse(self.app.memo_busy)
            self.assertEqual(fakes.calls,[])

    def test_unavailable_mention_and_full_access_do_not_spawn(self):
        self.assertEqual(self.post("/api/send",{"text":"@acp-test hello"})[0],409)
        self.assertEqual(self.post("/api/send",{"text":"@acp-unknown hello"})[0],409)
        self.enable()
        self.assertEqual(self.post("/api/panel",{"full":True})[0],409)
        self.assertEqual(self.post("/api/send",{"text":"@acp-test hello","attachments":["missing"]})[0],409)
        self.assertFalse(self.app.start_turn("@acp-test hello","reply",remote=True)[0])
        self.assertFalse(self.log.exists())

    def test_stop_terminates_prompt_and_releases_busy(self):
        self.enable()
        self.scenario.write_text(json.dumps({"log":str(self.log),"behavior":"hang"}))
        self.assertEqual(self.post("/api/send",{"text":"@acp-test hello"})[0],200)
        end=time.monotonic()+8
        while time.monotonic()<end and not self.prompts():
            time.sleep(.025)
        self.assertTrue(self.prompts())
        self.assertEqual(self.post("/api/stop",{})[0],200)
        self._wait_idle(timeout=6)
        for r in self.records():
            if r.get("hello"):
                self.assertTrue(pid_gone(r["pid"]))

    def test_same_family_review_is_rejected(self):
        self.enable()
        self.assertEqual(self.post("/api/send",{"text":"@acp-test hello"})[0],200)
        m = next(m for m in self._wait_idle()["messages"] if m["role"]=="acp-test")
        self.assertEqual(self.post("/api/verify",{"seq":m["seq"],"reviewer":"claude"})[0],400)
        # No native fallback: a pinned mismatch is an error on the selected agent.
        self.app.agent_registry.approved["acp-test"]="wrong"
        self.assertEqual(self.post("/api/send",{"text":"@acp-test hello again"})[0],200)
        m = [m for m in self._wait_idle()["messages"] if m["role"]=="acp-test"][-1]
        self.assertEqual(m["kind"],"error")
        self.assertEqual(len(self.prompts()),1)

    def test_live_draft_streams_before_reply_is_saved(self):
        self.enable()
        self.scenario.write_text(json.dumps({"log":str(self.log),"reply":["first"," second"],"chunk_delay":0.7}))
        self.assertEqual(self.post("/api/send",{"text":"@acp-test hello"})[0],200)
        observed = False
        end = time.monotonic()+6
        while time.monotonic()<end:
            _,_,state = self._api_get("/api/state", token=self.token)
            if state["busy"] and state["drafts"].get("acp-test",{}).get("text")=="first":
                observed = True
                break
            time.sleep(.025)
        self.assertTrue(observed)
        m=next(m for m in self._wait_idle()["messages"] if m["role"]=="acp-test")
        self.assertEqual(m["text"],"first second")

    def test_mode_and_model_drift_abort(self):
        self.enable()
        for behavior in ("mode_drift","model_drift"):
            self.scenario.write_text(json.dumps({"log":str(self.log),"behavior":behavior}))
            self.assertEqual(self.post("/api/send",{"text":"@acp-test hello"})[0],200)
            m=[m for m in self._wait_idle()["messages"] if m["role"]=="acp-test"][-1]
            self.assertEqual(m["kind"],"error")
            self.assertIn("changed",m["text"])

    def test_explicit_native_review_of_acp_reply(self):
        import re
        self.enable()
        self.assertEqual(self.post("/api/send",{"text":"@acp-test hello"})[0],200)
        m=next(m for m in self._wait_idle()["messages"] if m["role"]=="acp-test")
        fakes=FakeRunners()
        def review(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            digest=re.search(r'"artifact_manifest_sha256"\s*:\s*"([0-9a-f]{64})"',rules+"\n"+convo)
            self.assertIsNotNone(digest)
            return {"ok":True,"text":json.dumps(dict(schema_version=1, artifact_manifest_sha256=digest.group(1),
                  verdict="approve", findings=[], checks=["Checked"])),"meta":{}}
        fakes.set_sequence("gpt",[review])
        with fakes.patched(self.gc):
            status,_,r=self.post("/api/verify",{"seq":m["seq"],"reviewer":"gpt"})
        self.assertEqual(status,200,r)
        self.assertEqual(r["reviewer"],"gpt")
        self.assertEqual(r["status"],"delivered")
        self.assertEqual(r["calls"],1)
