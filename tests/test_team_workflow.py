import hashlib
import json
import threading
import unittest

from tests.test_http_e2e import _ServerTestBase
from tests.fakes import FakeRunners

class TeamWorkflowTests(_ServerTestBase):
    def post(self, path, body):
        return self._api_post(path, body, token=self.token)
    def setup_team(self, **kw):
        t=dict(orchestrator="gpt",coordinator="gemini",executors=["gemini"],verifier="",policy="adaptive")
        t.update(kw)
        chosen=list(dict.fromkeys([t["orchestrator"],t["coordinator"],*t["executors"],t["verifier"]]))
        return self.post("/api/panel",{"conversation_mode":"team","participants":[a for a in chosen if a],"team":t})
    def test_direct_and_mode_switch_preserve_history(self):
        self.assertEqual(self.post("/api/new",{"conversation_mode":"direct","participants":["gpt"]})[0],200)
        from aigc.storage.chats import Chat
        self.assertEqual(Chat.load(self.app.chat.id).panel["conversation_mode"],"direct")
        f=FakeRunners();f.set_reply("gpt","hello")
        with f.patched(self.gc):
            self.assertEqual(self.post("/api/send",{"text":"Hi"})[0],200)
            s=self._wait_idle()
        self.assertEqual([c["aid"] for c in f.calls],["gpt"])
        self.assertEqual(self.setup_team()[0],200)
        self.assertEqual(self.app.chat.id,s["chat_id"])
        self.assertEqual(len(self.app.chat.messages),2)
        from aigc.storage.chats import Chat
        self.assertEqual(Chat.load(s["chat_id"]).panel["conversation_mode"],"team")
        self.assertEqual(self.post("/api/panel",{"conversation_mode":"direct","participants":["gpt","gemini"]})[0],200)
        self.assertEqual(len(self.app.chat.messages),2)

    def test_adaptive_simple_one_call(self):
        self.assertEqual(self.setup_team(instructions={"orchestrator":"Be concise."})[0],200)
        f=FakeRunners();f.set_reply("gpt",'{"action":"direct","answer":"Four."}')
        with f.patched(self.gc):
            self.assertEqual(self.post("/api/send",{"text":"2+2?"})[0],200)
            s=self._wait_idle()
        self.assertEqual(len(f.calls),1)
        self.assertIn("Be concise.",f.calls[0]["rules"])
        self.assertEqual(s["messages"][-1]["text"],"Four.")
        self.assertEqual(s["messages"][-1]["meta"]["team_calls"],1)
        self.assertFalse(f.calls[0]["sel"]["web"])
        self.assertEqual(f.calls[0]["att"],{"images":[],"dirs":[]})
    def test_delegation_synthesis_and_verification(self):
        self.assertEqual(self.setup_team(verifier="claude",policy="always")[0],200)
        f=FakeRunners()
        f.set_sequence("gpt",[{"ok":True,"text":'{"action":"delegate","tasks":["Analyze"]}'},{"ok":True,"text":"Final result"}])
        f.set_sequence("gemini",[{"ok":True,"text":'{"assignments":[{"task":0,"agent":"gemini"}]}'},{"ok":True,"text":"Evidence"}])
        f.set_reply("claude",json.dumps({"sha256":hashlib.sha256(b"Final result").hexdigest(),"verdict":"approve","reason":"Checked"}))
        with f.patched(self.gc):
            self.assertEqual(self.post("/api/send",{"text":"Analyze this"})[0],200)
            s=self._wait_idle()
        self.assertEqual([c["aid"] for c in f.calls],["gpt","gemini","gemini","gpt","claude"])
        self.assertEqual(len(s["messages"]),2)
        m=s["messages"][-1]
        self.assertEqual(m["text"],"Final result")
        self.assertTrue(m["meta"]["team_verified"])
        self.assertEqual(len(m["meta"]["team_activity"]),5)
        self.assertIn("Evidence",f.calls[3]["convo"])
        self.assertEqual(self.post("/api/retry",{"seq":m["seq"]})[0],409)
    def test_bad_assignment_and_plan_stop_no_fallback(self):
        self.assertEqual(self.setup_team()[0],200)
        for plan,coord,count in [
          ('{"action":"delegate","tasks":["Analyze"]}','{"assignments":[{"task":0,"agent":"claude"}]}',2),
          ('{"action":"delegate","tasks":["1","2","3","4"]}',"unused",1),
          ("invalid JSON","unused",1)]:
            f=FakeRunners();f.set_reply("gpt",plan);f.set_reply("gemini",coord)
            with f.patched(self.gc):
                self.assertEqual(self.post("/api/send",{"text":"Analyze"})[0],200)
                s=self._wait_idle()
            self.assertEqual(len(f.calls),count)
            self.assertEqual(s["messages"][-1]["kind"],"error")
    def test_rejected_or_unbound_verdict(self):
        self.assertEqual(self.setup_team(verifier="claude")[0],200)
        for verdict in [{"sha256":"wrong","verdict":"approve","reason":"x"},
                        {"sha256":hashlib.sha256(b"draft").hexdigest(),"verdict":"reject","reason":"Unsupported"}]:
            f=FakeRunners();f.set_reply("gpt",'{"action":"direct","answer":"draft"}');f.set_reply("claude",json.dumps(verdict))
            with f.patched(self.gc):
                self.assertEqual(self.post("/api/send",{"text":"Check"})[0],200)
                s=self._wait_idle()
            self.assertEqual(s["messages"][-1]["kind"],"error")
            self.assertFalse(s["messages"][-1]["meta"]["team_verified"])
    def test_cancellation_and_role_restrictions(self):
        self.assertEqual(self.setup_team(verifier="gpt")[0],409)
        self.assertEqual(self.setup_team()[0],200)
        self.assertEqual(self.post("/api/panel",{"full":True})[0],409)
        self.assertEqual(self.post("/api/send",{"text":"x","attachments":["x"]})[0],409)
        self.assertFalse(self.app.start_turn("x","reply",remote=True)[0])
        started=threading.Event();release=threading.Event()
        f=FakeRunners();f.set_blocking("gpt","partial",started,release)
        with f.patched(self.gc):
            self.assertEqual(self.post("/api/send",{"text":"Analyze"})[0],200)
            self.assertTrue(started.wait(3))
            self.assertEqual(self.post("/api/stop",{})[0],200)
            self._wait_idle()
        self.assertEqual(len(f.calls),1)

    def test_native_subprocess_pipeline(self):
        self.assertEqual(self.setup_team(policy="always")[0],200)
        self.fake_clis.set_queue("gpt",[
            {"mode":"ok","text":'{"action":"delegate","tasks":["Analyze"]}'},
            {"mode":"ok","text":"Final synthesized answer"}])
        self.fake_clis.set_queue("gemini",[
            {"mode":"ok","text":'{"assignments":[{"task":0,"agent":"gemini"}]}'},
            {"mode":"ok","text":"Executor evidence"}])
        self.assertEqual(self.post("/api/send",{"text":"Analyze this"})[0],200)
        s=self._wait_idle()
        m=s["messages"][-1]
        self.assertEqual(m["kind"],"msg",m)
        self.assertEqual(m["text"],"Final synthesized answer")
        self.assertEqual(m["meta"]["team_calls"],4)
