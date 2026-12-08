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
        self.assertEqual(self.post("/api/panel",{"full":True})[0],200)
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

    def test_merged_orchestrator_coordinator_saves_one_call(self):
        self.assertEqual(self.setup_team(orchestrator="gpt",coordinator="gpt",executors=["gemini"],policy="always")[0],200)
        f=FakeRunners()
        f.set_sequence("gpt",[
            {"ok":True,"text":'{"action":"delegate","tasks":["Inspect repo"],"assignments":[{"task":0,"agent":"gemini"}]}'},
            {"ok":True,"text":"Merged final answer"}])
        f.set_reply("gemini","Repo evidence")
        with f.patched(self.gc):
            self.assertEqual(self.post("/api/send",{"text":"Inspect this"})[0],200)
            s=self._wait_idle()
        # 3 calls total: combined plan+assign (gpt), executor (gemini), synthesis (gpt)
        self.assertEqual([c["aid"] for c in f.calls],["gpt","gemini","gpt"])
        m=s["messages"][-1]
        self.assertEqual(m["kind"],"msg",m)
        self.assertEqual(m["text"],"Merged final answer")
        self.assertEqual(m["meta"]["team_calls"],3)
        self.assertEqual([a["role"] for a in m["meta"]["team_activity"]],["orchestrator","executor","synthesis"])
        self.assertIn("Repo evidence",f.calls[2]["convo"])

        # Invalid or unauthorized inline assignments in merged plan must fail closed in 1 call
        for bad in (
            '{"action":"delegate","tasks":["Inspect"],"assignments":[]}',
            '{"action":"delegate","tasks":["Inspect"],"assignments":[{"task":0,"agent":"claude"}]}',
        ):
            f2=FakeRunners();f2.set_reply("gpt",bad)
            with f2.patched(self.gc):
                self.assertEqual(self.post("/api/send",{"text":"Try bad merged"})[0],200)
                s2=self._wait_idle()
            self.assertEqual(len(f2.calls),1)
            self.assertEqual(s2["messages"][-1]["kind"],"error")

    def test_team_prompts_deterministic_fence_and_low_effort_for_json_stages(self):
        import re
        self.assertEqual(self.setup_team(orchestrator="gpt",coordinator="gemini",executors=["gemini"],policy="always")[0],200)
        # Set high effort on both agents so we can verify JSON planning/assignment stages override to low
        self.assertEqual(self.post("/api/panel",{
            "agents":{"gpt":{"effort":"high"},"gemini":{"effort":"high"}}
        })[0],200)

        f1=FakeRunners()
        f1.set_sequence("gpt",[
            {"ok":True,"text":'{"action":"delegate","tasks":["Step 1"]}'},
            {"ok":True,"text":"Answer 1"}])
        f1.set_sequence("gemini",[
            {"ok":True,"text":'{"assignments":[{"task":0,"agent":"gemini"}]}'},
            {"ok":True,"text":"Work 1"}])
        with f1.patched(self.gc):
            self.assertEqual(self.post("/api/send",{"text":"First task"})[0],200)
            self._wait_idle()

        f2=FakeRunners()
        f2.set_sequence("gpt",[
            {"ok":True,"text":'{"action":"delegate","tasks":["Step 2"]}'},
            {"ok":True,"text":"Answer 2"}])
        f2.set_sequence("gemini",[
            {"ok":True,"text":'{"assignments":[{"task":0,"agent":"gemini"}]}'},
            {"ok":True,"text":"Work 2"}])
        with f2.patched(self.gc):
            self.assertEqual(self.post("/api/send",{"text":"Second task"})[0],200)
            self._wait_idle()

        # Distinct o != c still runs both orchestrator and coordinator (4 calls)
        self.assertEqual([c["aid"] for c in f1.calls],["gpt","gemini","gemini","gpt"])
        # JSON planning (orchestrator) and assignment (coordinator) force effort="low"
        self.assertEqual(f1.calls[0]["sel"]["effort"],"low")
        self.assertEqual(f1.calls[1]["sel"]["effort"],"low")
        # Executor and synthesis preserve configured effort
        self.assertEqual(f1.calls[2]["sel"]["effort"],"high")
        self.assertEqual(f1.calls[3]["sel"]["effort"],"high")

        # Prompt head is static framing (no volatile random DATA-<nonce> at head) and fence is deterministic per thread
        p1, p2 = f1.calls[0]["convo"], f2.calls[0]["convo"]
        self.assertFalse(p1.startswith("DATA-"))
        self.assertTrue(p1.startswith("Team workflow stage: orchestrator."))
        m1=re.search(r"DATA-[0-9a-f]{32}",p1)
        m2=re.search(r"DATA-[0-9a-f]{32}",p2)
        self.assertIsNotNone(m1)
        self.assertIsNotNone(m2)
        self.assertEqual(m1.group(0),m2.group(0))
        # Static prefix before payload is identical across turns in the same thread
        self.assertEqual(p1.split("BEGIN " + m1.group(0))[0], p2.split("BEGIN " + m2.group(0))[0])
