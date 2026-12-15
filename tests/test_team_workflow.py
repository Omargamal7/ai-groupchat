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


class TeamDagBoardTests(unittest.TestCase):
    def _team(self, **kw):
        base = {
            "orchestrator": "gpt",
            "coordinator": "gpt",
            "executors": ["gemini", "claude"],
            "verifier": "",
            "policy": "always",
            "instructions": {
                "orchestrator": "Plan cleanly.",
                "coordinator": "Assign cleanly.",
                "executor": "Execute cleanly.",
                "verifier": "Verify cleanly.",
            },
        }
        base.update(kw)
        return base

    def test_diamond_dag_parallel_execution_and_dependency_barriers(self):
        from aigc.chat.team import run_team

        diamond_plan = {
            "action": "delegate",
            "tasks": [
                {"id": "t1", "title": "Root", "desc": "Inspect codebase", "agent": "gemini", "depends_on": []},
                {"id": "t2", "title": "Branch A", "desc": "Analyze backend", "agent": "gemini", "depends_on": ["t1"]},
                {"id": "t3", "title": "Branch B", "desc": "Analyze frontend", "agent": "claude", "depends_on": ["t1"]},
                {"id": "t4", "title": "Merge", "desc": "Combine findings", "agent": "claude", "depends_on": ["t2", "t3"]},
            ],
        }

        lock = threading.Lock()
        active = 0
        peak_active = 0
        done_flags = {tid: threading.Event() for tid in ("t1", "t2", "t3", "t4")}
        parallel_barrier = threading.Barrier(2, timeout=3.0)
        order = []
        activity = []
        snapshots = []

        def call(aid, role, system, prompt):
            nonlocal active, peak_active
            if role == "orchestrator":
                return json.dumps(diamond_plan)
            if role == "synthesis":
                self.assertIn("out-t1", prompt)
                self.assertIn("out-t4", prompt)
                return "Diamond synthesized answer"
            self.assertEqual(role, "executor")
            if "Inspect codebase" in prompt:
                tid = "t1"
            elif "Analyze backend" in prompt:
                tid = "t2"
            elif "Analyze frontend" in prompt:
                tid = "t3"
            elif "Combine findings" in prompt:
                tid = "t4"
            else:
                raise AssertionError(f"Unexpected executor prompt: {prompt[:200]}")

            with lock:
                active += 1
                peak_active = max(peak_active, active)
                order.append(("start", tid))
            try:
                if tid in ("t2", "t3"):
                    # Barrier enforcement: t1 must already be complete before t2 or t3 starts.
                    self.assertTrue(done_flags["t1"].is_set(), f"{tid} started before t1 completed")
                    # Proves t2 and t3 run truly in parallel; sequential execution would time out.
                    parallel_barrier.wait()
                elif tid == "t4":
                    self.assertTrue(done_flags["t2"].is_set(), "t4 started before t2 completed")
                    self.assertTrue(done_flags["t3"].is_set(), "t4 started before t3 completed")
                return f"out-{tid}"
            finally:
                with lock:
                    active -= 1
                    order.append(("end", tid))
                done_flags[tid].set()

        def on_board_update(snap):
            # Ensure every snapshot is JSON-serializable and detached from live engine state.
            encoded = json.dumps(snap)
            snapshots.append(json.loads(encoded))
            snap["status"] = "MUTATED_BY_CALLBACK"

        res = run_team(
            self._team(),
            "Run diamond workflow",
            {"chat_id": "diamond-1"},
            call,
            lambda: False,
            lambda r, a, s, t: activity.append((r, a, s, t)),
            seed="diamond-1",
            on_board_update=on_board_update,
        )

        # Backward-compatible 3-tuple unpacking + structured TeamResult attributes/dict keys
        answer, calls, verified = res
        self.assertEqual(answer, "Diamond synthesized answer")
        self.assertEqual(calls, 6)  # 1 merged plan+assign + 4 executors + 1 synthesis
        self.assertFalse(verified)
        self.assertFalse(res.paused)
        self.assertFalse(res["paused"])
        self.assertIsNone(res.pending_question)
        self.assertEqual(res.board["status"], "completed")
        self.assertEqual([t["status"] for t in res.board["tasks"]], ["done", "done", "done", "done"])
        self.assertEqual(peak_active, 2)
        self.assertTrue(snapshots)
        self.assertEqual(snapshots[-1]["status"], "completed")

    def test_parallel_cap_strictly_never_exceeds_two_workers(self):
        from aigc.chat.team import run_team

        four_independent = {
            "action": "delegate",
            "tasks": [
                {"id": "t1", "desc": "Job 1", "agent": "gemini", "depends_on": []},
                {"id": "t2", "desc": "Job 2", "agent": "claude", "depends_on": []},
                {"id": "t3", "desc": "Job 3", "agent": "gemini", "depends_on": []},
                {"id": "t4", "desc": "Job 4", "agent": "claude", "depends_on": []},
            ],
        }

        lock = threading.Lock()
        active = 0
        peak_active = 0
        entered = 0
        wave1_barrier = threading.Barrier(2, timeout=3.0)
        wave2_barrier = threading.Barrier(2, timeout=3.0)

        def call(aid, role, system, prompt):
            nonlocal active, peak_active, entered
            if role == "orchestrator":
                return json.dumps(four_independent)
            if role == "synthesis":
                return "All 4 jobs complete"
            with lock:
                active += 1
                peak_active = max(peak_active, active)
                slot = entered
                entered += 1
            try:
                if slot < 2:
                    wave1_barrier.wait()
                else:
                    wave2_barrier.wait()
                return f"done-{slot}"
            finally:
                with lock:
                    active -= 1

        # Even if caller passes max_workers=5, executor MUST cap strictly at 2.
        res = run_team(
            self._team(),
            "Run 4 independent jobs",
            {"chat_id": "cap-test"},
            call,
            lambda: False,
            lambda r, a, s, t: None,
            seed="cap-test",
            max_workers=5,
        )
        self.assertEqual(res.answer, "All 4 jobs complete")
        self.assertEqual(peak_active, 2)
        self.assertEqual([t["status"] for t in res.board["tasks"]], ["done", "done", "done", "done"])

    def test_dag_cycle_and_invalid_depends_on_fail_closed(self):
        from aigc.chat.team import run_team, validate_task_dag

        bad_plans = [
            # Self-dependency
            [{"id": "t1", "desc": "Self", "agent": "gemini", "depends_on": ["t1"]}],
            # 2-node cycle
            [
                {"id": "t1", "desc": "A", "agent": "gemini", "depends_on": ["t2"]},
                {"id": "t2", "desc": "B", "agent": "claude", "depends_on": ["t1"]},
            ],
            # 3-node cycle after valid root
            [
                {"id": "t1", "desc": "Root", "agent": "gemini", "depends_on": []},
                {"id": "t2", "desc": "B", "agent": "gemini", "depends_on": ["t1", "t4"]},
                {"id": "t3", "desc": "C", "agent": "claude", "depends_on": ["t2"]},
                {"id": "t4", "desc": "D", "agent": "claude", "depends_on": ["t3"]},
            ],
            # Unknown dependency ID
            [
                {"id": "t1", "desc": "A", "agent": "gemini", "depends_on": ["t99"]},
            ],
            # Duplicate task IDs
            [
                {"id": "t1", "desc": "A", "agent": "gemini", "depends_on": []},
                {"id": "t1", "desc": "B", "agent": "claude", "depends_on": []},
            ],
            # Non-list depends_on
            [
                {"id": "t1", "desc": "A", "agent": "gemini", "depends_on": "t0"},
            ],
        ]

        for tasks in bad_plans:
            with self.assertRaises(ValueError):
                validate_task_dag(tasks)

            seen_roles = []

            def call(aid, role, system, prompt, _tasks=tasks):
                seen_roles.append(role)
                if role == "orchestrator":
                    return json.dumps({"action": "delegate", "tasks": _tasks})
                raise AssertionError(f"Should fail closed before running {role}")

            with self.assertRaises(ValueError):
                run_team(
                    self._team(coordinator="gemini"),
                    "Bad DAG",
                    {"chat_id": "bad-dag"},
                    call,
                    lambda: False,
                    lambda r, a, s, t: None,
                    seed="bad-dag",
                )
            # Failed immediately after orchestrator: neither coordinator nor any executor ran.
            self.assertEqual(seen_roles, ["orchestrator"])

    def test_dependency_output_forwarding_in_deterministic_tail_fences(self):
        import re
        from aigc.chat.team import run_team

        dag_plan = {
            "action": "delegate",
            "tasks": [
                {"id": "t1", "title": "Gather", "desc": "Step Gather", "agent": "gemini", "depends_on": []},
                {"id": "t2", "title": "Left", "desc": "Step Left", "agent": "gemini", "depends_on": ["t1"]},
                {"id": "t3", "title": "Right", "desc": "Step Right", "agent": "claude", "depends_on": ["t1"]},
                {"id": "t4", "title": "Join", "desc": "Step Join", "agent": "claude", "depends_on": ["t2", "t3"]},
            ],
        }

        def run_once():
            prompts = {}

            def call(aid, role, system, prompt):
                if role == "orchestrator":
                    return json.dumps(dag_plan)
                if role == "synthesis":
                    return "Joined answer"
                for tid, marker in (("t1", "Step Gather"), ("t2", "Step Left"), ("t3", "Step Right"), ("t4", "Step Join")):
                    if marker in prompt:
                        prompts[tid] = prompt
                        return f"PAYLOAD_{tid}_SECRET"
                raise AssertionError("Unknown task")

            res = run_team(
                self._team(),
                "Forward deps",
                {"chat_id": "det-seed-42"},
                call,
                lambda: False,
                lambda r, a, s, t: None,
                seed="det-seed-42",
            )
            self.assertEqual(res.answer, "Joined answer")
            return prompts

        p_first = run_once()
        p_second = run_once()

        # Root task has static head and no dependency fences
        self.assertTrue(p_first["t1"].startswith("Team workflow stage: executor."))
        self.assertNotIn("Dependency output (", p_first["t1"])

        # t2 and t3 receive t1 output in deterministic tail fences after Workflow payload
        for branch in ("t2", "t3"):
            p = p_first[branch]
            self.assertIn("Dependency output (t1)", p)
            self.assertIn("PAYLOAD_t1_SECRET", p)
            self.assertGreater(p.index("Dependency output (t1)"), p.index("Workflow payload"))

        # t4 receives both t2 and t3 outputs in deterministic tail fences
        p4 = p_first["t4"]
        self.assertIn("Dependency output (t2)", p4)
        self.assertIn("Dependency output (t3)", p4)
        self.assertIn("PAYLOAD_t2_SECRET", p4)
        self.assertIn("PAYLOAD_t3_SECRET", p4)
        self.assertGreater(p4.index("Dependency output (t2)"), p4.index("Workflow payload"))
        self.assertGreater(p4.index("Dependency output (t3)"), p4.index("Dependency output (t2)"))

        # Deterministic fence markers across identical seeds
        for tid in ("t1", "t2", "t3", "t4"):
            m1 = re.findall(r"DATA-[0-9a-f]{32}", p_first[tid])
            m2 = re.findall(r"DATA-[0-9a-f]{32}", p_second[tid])
            self.assertTrue(m1)
            self.assertEqual(m1, m2)

    def test_ask_user_question_pause_and_resume_skips_done_tasks(self):
        from aigc.chat.team import extract_user_question, resume_team_board, run_team

        # Verify detection formats and non-triggering prose
        self.assertEqual(
            extract_user_question('{"ask_user_question": "Which region?"}'),
            "Which region?",
        )
        self.assertEqual(
            extract_user_question('```json\n{"ask_user_question": "Confirm branch?"}\n```'),
            "Confirm branch?",
        )
        self.assertEqual(
            extract_user_question('{"action": "ask_user_question", "question": "Proceed?"}'),
            "Proceed?",
        )
        self.assertEqual(
            extract_user_question("Need info.\nASK_USER_QUESTION: Which target environment?"),
            "Which target environment?",
        )
        self.assertEqual(extract_user_question("Normal answer mentioning ask_user_question inline."), "")

        plan = {
            "action": "delegate",
            "tasks": [
                {"id": "t1", "title": "Sibling OK", "desc": "Check lint", "agent": "gemini", "depends_on": []},
                {"id": "t2", "title": "Need Input", "desc": "Prepare deploy", "agent": "claude", "depends_on": []},
                {"id": "t3", "title": "Finalize", "desc": "Run release", "agent": "gemini", "depends_on": ["t1", "t2"]},
            ],
        }

        exec_counts = {"t1": 0, "t2": 0, "t3": 0}
        t2_prompts = []
        t3_prompts = []
        sibling_barrier = threading.Barrier(2, timeout=3.0)
        pause_updates = []
        resume_updates = []

        def call_initial(aid, role, system, prompt):
            if role == "orchestrator":
                return json.dumps(plan)
            if role == "synthesis":
                raise AssertionError("Synthesis must not run while paused")
            if "Check lint" in prompt:
                exec_counts["t1"] += 1
                sibling_barrier.wait()
                return "LINT_CLEAN_OK"
            if "Prepare deploy" in prompt:
                exec_counts["t2"] += 1
                t2_prompts.append(prompt)
                sibling_barrier.wait()
                return "ASK_USER_QUESTION: Which target environment?"
            if "Run release" in prompt:
                exec_counts["t3"] += 1
                raise AssertionError("Downstream task t3 must not run while t2 is waiting_user")
            raise AssertionError("Unexpected prompt")

        res1 = run_team(
            self._team(),
            "Deploy release",
            {"chat_id": "pause-resume-1"},
            call_initial,
            lambda: False,
            lambda r, a, s, t: None,
            seed="pause-resume-1",
            on_board_update=lambda b: pause_updates.append(b),
        )

        self.assertTrue(res1.paused)
        self.assertTrue(res1["paused"])
        self.assertEqual(
            res1.pending_question,
            {"task_id": "t2", "agent": "claude", "question": "Which target environment?"},
        )
        self.assertEqual(res1.board["status"], "waiting_user")
        by_id = {t["id"]: t for t in res1.board["tasks"]}
        self.assertEqual(by_id["t1"]["status"], "done")
        self.assertEqual(by_id["t1"]["output"], "LINT_CLEAN_OK")
        self.assertEqual(by_id["t2"]["status"], "waiting_user")
        self.assertEqual(by_id["t2"]["question"], "Which target environment?")
        self.assertEqual(by_id["t3"]["status"], "blocked")
        self.assertEqual(exec_counts, {"t1": 1, "t2": 1, "t3": 0})
        self.assertEqual(pause_updates[-1]["status"], "waiting_user")

        # Invalid resume requests must fail closed
        with self.assertRaises(ValueError):
            resume_team_board(
                res1.board, "t99", "staging", self._team(), {"chat_id": "pause-resume-1"},
                lambda *a: "x", lambda: False, lambda *a: None,
            )
        with self.assertRaises(ValueError):
            resume_team_board(
                res1.board, "t1", "staging", self._team(), {"chat_id": "pause-resume-1"},
                lambda *a: "x", lambda: False, lambda *a: None,
            )

        def call_resume(aid, role, system, prompt):
            if role == "synthesis":
                self.assertIn("LINT_CLEAN_OK", prompt)
                self.assertIn("DEPLOY_PLAN_STAGING", prompt)
                self.assertIn("RELEASE_DONE_STAGING", prompt)
                return "Deployed to staging after user confirmation."
            if "Check lint" in prompt:
                exec_counts["t1"] += 1
                raise AssertionError("Already-done task t1 MUST be skipped on resume")
            if "Prepare deploy" in prompt:
                exec_counts["t2"] += 1
                t2_prompts.append(prompt)
                return "DEPLOY_PLAN_STAGING"
            if "Run release" in prompt:
                exec_counts["t3"] += 1
                t3_prompts.append(prompt)
                return "RELEASE_DONE_STAGING"
            raise AssertionError(f"Unexpected resume call: {role} {prompt[:160]}")

        res2 = resume_team_board(
            res1.board,
            "t2",
            "Use staging-eu",
            self._team(),
            {"chat_id": "pause-resume-1"},
            call_resume,
            lambda: False,
            lambda r, a, s, t: None,
            on_board_update=lambda b: resume_updates.append(b),
        )

        answer, calls, verified = res2
        self.assertFalse(res2.paused)
        self.assertIsNone(res2.pending_question)
        self.assertEqual(answer, "Deployed to staging after user confirmation.")
        self.assertEqual(calls, 3)  # t2 re-run + t3 + synthesis (t1 skipped!)
        self.assertFalse(verified)
        self.assertEqual(exec_counts, {"t1": 1, "t2": 2, "t3": 1})
        self.assertEqual(res2.board["status"], "completed")
        self.assertEqual([t["status"] for t in res2.board["tasks"]], ["done", "done", "done"])
        # User answer injected in deterministic tail fence for resumed task t2
        self.assertIn("User answer (t2)", t2_prompts[-1])
        self.assertIn("Use staging-eu", t2_prompts[-1])
        # Downstream task t3 received both preserved t1 output and new t2 output
        self.assertIn("LINT_CLEAN_OK", t3_prompts[0])
        self.assertIn("DEPLOY_PLAN_STAGING", t3_prompts[0])
        self.assertEqual(resume_updates[-1]["status"], "completed")

        # Also test JSON {"ask_user_question": "..."} pause trigger end-to-end
        json_pause_plan = {
            "action": "delegate",
            "tasks": [{"id": "t1", "desc": "Confirm key", "agent": "gemini", "depends_on": []}],
        }
        res_json = run_team(
            self._team(),
            "Need JSON pause",
            {"chat_id": "pause-json"},
            lambda aid, role, s, p: json.dumps(json_pause_plan) if role == "orchestrator" else '{"ask_user_question": "Approve rollout?"}',
            lambda: False,
            lambda *a: None,
            seed="pause-json",
        )
        self.assertTrue(res_json.paused)
        self.assertEqual(res_json.pending_question, {"task_id": "t1", "agent": "gemini", "question": "Approve rollout?"})

    def test_stop_flag_cancels_mid_dag_without_launching_downstream(self):
        from aigc.chat.team import run_team

        dag_plan = {
            "action": "delegate",
            "tasks": [
                {"id": "t1", "desc": "Step 1", "agent": "gemini", "depends_on": []},
                {"id": "t2", "desc": "Step 2", "agent": "gemini", "depends_on": ["t1"]},
                {"id": "t3", "desc": "Step 3", "agent": "claude", "depends_on": ["t1"]},
                {"id": "t4", "desc": "Step 4", "agent": "claude", "depends_on": ["t2", "t3"]},
            ],
        }
        stop_flag = threading.Event()
        called_tasks = []
        updates = []

        def call(aid, role, system, prompt):
            if role == "orchestrator":
                return json.dumps(dag_plan)
            if "Step 1" in prompt:
                called_tasks.append("t1")
                stop_flag.set()
                return "partial-t1"
            called_tasks.append(role)
            raise AssertionError(f"Cancelled DAG must not start downstream stage: {role}")

        with self.assertRaises(InterruptedError):
            run_team(
                self._team(),
                "Cancel mid DAG",
                {"chat_id": "cancel-dag"},
                call,
                stop_flag.is_set,
                lambda r, a, s, t: None,
                seed="cancel-dag",
                on_board_update=lambda b: updates.append(b),
            )

        self.assertEqual(called_tasks, ["t1"])
        self.assertTrue(updates)
        final_board = updates[-1]
        self.assertEqual(final_board["status"], "cancelled")
        by_id = {t["id"]: t for t in final_board["tasks"]}
        self.assertEqual(by_id["t1"]["status"], "failed")
        self.assertEqual(by_id["t2"]["status"], "blocked")
        self.assertEqual(by_id["t3"]["status"], "blocked")
        self.assertEqual(by_id["t4"]["status"], "blocked")

    def test_separate_coordinator_dag_with_id_assignments_and_verifier(self):
        from aigc.chat.team import resume_team_board, run_team

        team = self._team(orchestrator="gpt", coordinator="gemini", executors=["gemini"], verifier="claude")
        plan = {
            "action": "delegate",
            "tasks": [
                {"id": "gather", "title": "Gather", "desc": "Gather facts", "depends_on": []},
                {"id": "draft", "title": "Draft", "desc": "Draft report", "depends_on": ["gather"]},
            ],
        }
        coord = {
            "assignments": [
                {"task": "gather", "agent": "gemini"},
                {"task": "draft", "agent": "gemini"},
            ]
        }

        def call_pause(aid, role, system, prompt):
            if role == "orchestrator":
                return json.dumps(plan)
            if role == "coordinator":
                return json.dumps(coord)
            if "Gather facts" in prompt:
                return "FACT_BUNDLE"
            if "Draft report" in prompt:
                return '{"ask_user_question": "Include appendix?"}'
            raise AssertionError(f"Unexpected role {role}")

        res1 = run_team(team, "Write report", {"chat_id": "v-dag"}, call_pause, lambda: False, lambda *a: None, seed="v-dag")
        self.assertTrue(res1.paused)
        self.assertEqual(res1.pending_question["task_id"], "draft")
        self.assertEqual(res1.board["tasks"][0]["status"], "done")
        self.assertEqual(res1.board["tasks"][1]["status"], "waiting_user")

        def call_finish(aid, role, system, prompt):
            if role == "executor":
                self.assertIn("FACT_BUNDLE", prompt)
                self.assertIn("Yes, concise appendix", prompt)
                return "REPORT_BODY_WITH_APPENDIX"
            if role == "synthesis":
                return "Final verified report"
            if role == "verifier":
                digest = hashlib.sha256(b"Final verified report").hexdigest()
                return json.dumps({"sha256": digest, "verdict": "approve", "reason": "Supported"})
            raise AssertionError(f"Unexpected role {role}")

        res2 = resume_team_board(
            res1.board, "draft", "Yes, concise appendix", team, {"chat_id": "v-dag"},
            call_finish, lambda: False, lambda *a: None,
        )
        answer, calls, verified = res2
        self.assertFalse(res2.paused)
        self.assertEqual(answer, "Final verified report")
        self.assertEqual(calls, 3)  # draft re-run + synthesis + verifier
        self.assertTrue(verified)
        self.assertTrue(res2.board["verified"])
        self.assertEqual(res2.board["calls"], 7)  # 4 initial + 3 resume

    def test_task_desc_accepts_up_to_4000_chars_and_reports_clear_error_over_limit(self):
        from aigc.chat.team import MAX_TASK_DESC_CHARS, resume_team_board, run_team

        self.assertEqual(MAX_TASK_DESC_CHARS, 4000)
        long_desc = "Audit Begoodboy pipeline: " + ("X" * 3500)
        seen_rules = []
        plan_ok = {
            "action": "delegate",
            "tasks": [{"id": "t1", "title": "Long audit", "desc": long_desc, "depends_on": []}],
            "assignments": [{"task": 0, "agent": "gemini"}],
        }

        def call_ok(aid, role, system, prompt):
            if role == "orchestrator":
                seen_rules.append(system)
                return json.dumps(plan_ok)
            if role == "executor":
                return "ASK_USER_QUESTION: Confirm scope?"
            raise AssertionError(f"Unexpected role {role}")

        res = run_team(self._team(), "Audit", {"chat_id": "desc-4k"}, call_ok, lambda: False, lambda *a: None, seed="desc-4k")
        self.assertTrue(res.paused)
        self.assertIn("<= 4000 chars", seen_rules[0])
        self.assertEqual(len(res.board["tasks"][0]["desc"]), len(long_desc))

        # Resuming a board with a 3500-char task desc also succeeds.
        def call_resume(aid, role, system, prompt):
            return "Done" if role == "executor" else "Final summary"

        res2 = resume_team_board(
            res.board, "t1", "All workflows", self._team(), {"chat_id": "desc-4k"},
            call_resume, lambda: False, lambda *a: None,
        )
        self.assertEqual(res2.answer, "Final summary")

        # Over 4000 chars fails closed with the exact task ID, length, and max limit.
        too_long = "Z" * (MAX_TASK_DESC_CHARS + 15)
        plan_bad = {
            "action": "delegate",
            "tasks": [{"id": "t2", "title": "Huge", "desc": too_long, "depends_on": []}],
            "assignments": [{"task": 0, "agent": "gemini"}],
        }
        with self.assertRaises(ValueError) as ctx:
            run_team(
                self._team(), "Audit", {"chat_id": "desc-over"},
                lambda aid, role, s, p: json.dumps(plan_bad),
                lambda: False, lambda *a: None, seed="desc-over",
            )
        err = str(ctx.exception)
        self.assertIn("task 't2' description", err)
        self.assertIn(str(len(too_long)), err)
        self.assertIn(f"max {MAX_TASK_DESC_CHARS}", err)
