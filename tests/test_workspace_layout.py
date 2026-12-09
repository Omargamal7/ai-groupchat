"""Workspace drawer structure, composer availability, and Wave 7B Phase C UI invariants."""
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

INDEX_PATH = Path(__file__).resolve().parents[1] / "aigc/interfaces/web/index.html"


class Layout(HTMLParser):
    VOID = {"area","base","br","col","embed","hr","img","input","link","meta","param","source","track","wbr"}
    def __init__(self):
        super().__init__()
        self.stack=[]
        self.ids={}
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        key=attrs.get("id")
        if key:
            self.ids.setdefault(key,[]).append(tuple(x[1] for x in self.stack if x[1]))
        if tag not in self.VOID:self.stack.append((tag,key))
    def handle_endtag(self,tag):
        for i in range(len(self.stack)-1,-1,-1):
            if self.stack[i][0]==tag:
                del self.stack[i:];break


def _extract_js_fn(js: str, name: str) -> str:
    m = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\(", js)
    if not m:
        raise AssertionError(f"Function {name} not found")
    idx = m.start()
    depth = 0
    started = False
    for pos in range(idx, len(js)):
        ch = js[pos]
        if ch == "{":
            depth += 1
            started = True
        elif ch == "}":
            depth -= 1
            if started and depth == 0:
                return js[idx : pos + 1]
    raise AssertionError(f"Unclosed function {name}")


class WorkspaceLayoutTests(unittest.TestCase):
    def test_workspace_owns_controls_and_composer_keeps_stop(self):
        html=INDEX_PATH.read_text(encoding="utf-8")
        tree=Layout();tree.feed(html)
        for key in (
            "lineup","brief","goalIn","verifyBtn","reviewDiffBtn","sumBtn","discussBtn","cmpBtn","kidsBtn","chats","freeOnly","setBtn",
            "wsTabControls","wsTabBoard","boardPane","boardQuestionWrap","boardTasksList","patchesList","skillsSection","skillsList","threadCliResume",
        ):
            self.assertEqual(len(tree.ids[key]),1,key)
            self.assertIn("workspaceRoot",tree.ids[key][0],key)
        for key in ("defAccessMode","dispatchMode","cliResume","settingsSkillsSummary"):
            self.assertEqual(len(tree.ids[key]),1,key)
            self.assertIn("sheetRoot",tree.ids[key][0],key)
        for key in ("sendBtn","skipBtn","stopBtn","input","clipBtn","workspaceBtn"):
            self.assertEqual(len(tree.ids[key]),1,key)
            self.assertNotIn("workspaceRoot",tree.ids[key][0],key)
            self.assertNotIn("sheetRoot",tree.ids[key][0],key)
        self.assertIn('["workspaceRoot", closeWorkspace]',html)
        self.assertIn('id="workspaceRoot" inert aria-hidden="true"',html)

    def test_phase_c_board_patches_settings_and_sse_hooks(self):
        html = INDEX_PATH.read_text(encoding="utf-8")
        # Task Board + AskUserQuestion
        for needle in (
            'id="boardPane"',
            'id="wsTabBoard"',
            "/api/team/board",
            "/api/team/board/answer",
            "team_board",
            "pending_question",
            "boardAnswerForm",
        ):
            self.assertIn(needle, html, f"Missing Board/AskUserQuestion hook: {needle}")

        # Typed Patch Artifact Cards + message patch reference badge
        for needle in (
            'id="patchesList"',
            "/api/patches",
            "/api/patches/apply",
            "/api/patches/reject",
            "expected_sha256",
            "diff_preview",
            "files_changed",
            "data-open-patch",
            "Approve &amp; Apply",
        ):
            self.assertIn(needle, html, f"Missing Patch Artifact hook: {needle}")

        # C1 / C3 / C4 settings & skills controls (approve_writes never implies full access)
        for needle in (
            'value="read_only"',
            'value="approve_writes"',
            'value="full"',
            "access_mode",
            "dispatch_mode",
            'id="dispatchMode"',
            "threadDispatchMode",
            "cli_resume",
            'id="cliResume"',
            'id="threadCliResume"',
            "/api/skills",
        ):
            self.assertIn(needle, html, f"Missing Phase C control hook: {needle}")
        self.assertIn('{access_mode: "approve_writes", full: false}', html)

        # Stdlib SSE client replacing 1 Hz polling
        for needle in (
            "new EventSource(",
            "/api/events?t=",
            "SSE_HEARTBEAT_MS",
            "connectEvents",
            "closeEvents",
            "beforeunload",
        ):
            self.assertIn(needle, html, f"Missing SSE client hook: {needle}")
        for ev in ('"state"', '"board"', '"patch"', '"activity"', '"done"'):
            self.assertIn(ev, html, f"Missing SSE event subscription: {ev}")

    @unittest.skipUnless(shutil.which("node"), "Node.js required to verify index.html JS")
    def test_inline_script_syntax_and_xss_safe_phase_c_renderers(self):
        html = INDEX_PATH.read_text(encoding="utf-8")
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        self.assertEqual(len(scripts), 1)
        js = scripts[0]

        node = shutil.which("node")
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tmp:
            tmp.write(js)
            tmp_path = Path(tmp.name)
        try:
            subprocess.run([node, "--check", str(tmp_path)], check=True, capture_output=True, text=True)
        finally:
            tmp_path.unlink(missing_ok=True)

        harness = "\n".join([
            _extract_js_fn(js, "esc"),
            _extract_js_fn(js, "fmtSize"),
            _extract_js_fn(js, "currentAccessMode"),
            _extract_js_fn(js, "safeStatusClass"),
            _extract_js_fn(js, "formatPatchStatus"),
            _extract_js_fn(js, "formatPatchBadgeText"),
            _extract_js_fn(js, "renderBoard"),
            _extract_js_fn(js, "renderPatches"),
            _extract_js_fn(js, "renderSkills"),
            _extract_js_fn(js, "nextPollDelay"),
            """
            const NAMES = { gpt: "GPT", claude: "Claude" };
            const SSE_HEARTBEAT_MS = 15000;
            let busy = false, sseConnected = false, lastBoardQuestionKey = "";
            let TEAM_BOARD = null, PATCHES = [], SKILLS = [];
            function makeEl(){
              return { innerHTML: "", textContent: "", className: "", hidden: false, classList: { toggle(){} }, querySelectorAll(){ return []; } };
            }
            const els = {
              boardStatusPill: makeEl(),
              boardSummary: makeEl(),
              boardQuestionWrap: makeEl(),
              boardTasksList: makeEl(),
              boardTabBadge: makeEl(),
              workspaceBtn: makeEl(),
              patchesList: makeEl(),
              patchesCountPill: makeEl(),
              skillsCount: makeEl(),
              skillsList: makeEl(),
              settingsSkillsSummary: makeEl(),
              boardAnswerForm: null,
            };
            const $ = id => els[id] || null;
            function syncBoardBadges(){}
            const xss = '<script>alert(1)</script>" onmouseover="x';
            TEAM_BOARD = {
              status: "waiting_user",
              task: "Fix " + xss,
              calls: 2,
              verified: false,
              pending_question: { task_id: "t2" + xss, agent: "claude", question: "Pick port? " + xss },
              tasks: [{
                id: "t1", title: "Title " + xss, desc: "Desc " + xss, agent: "gpt" + xss,
                depends_on: ["t0" + xss], status: "waiting_user" + xss, output: "Out " + xss,
              }],
            };
            PATCHES = [{
              id: "p1" + xss, summary: "Sum " + xss, status: "pending_approval", can_apply: true,
              agent: "gpt", files_changed: 1, insertions: 5, deletions: 2,
              files: [{ path: "a/" + xss + ".py", status: "modified" }],
              diff_preview: "+print(" + xss + ")",
              patch_sha256: "abcdef0123456789",
            }];
            SKILLS = [{ id: "rev" + xss, name: "Review " + xss, description: "Desc " + xss, triggers: ["trig" + xss], size_bytes: 512 }];
            renderBoard();
            renderPatches();
            renderSkills();
            sseConnected = false;
            const pollDisconnected = nextPollDelay(false, false);
            sseConnected = true;
            const pollConnected = nextPollDelay(false, false);
            const out = {
              boardSummary: els.boardSummary.innerHTML,
              boardQuestion: els.boardQuestionWrap.innerHTML,
              boardTasks: els.boardTasksList.innerHTML,
              patches: els.patchesList.innerHTML,
              skills: els.skillsList.innerHTML,
              badgeText: formatPatchBadgeText(PATCHES[0].id),
              accessApprove: currentAccessMode({ access_mode: "approve_writes", full: false }),
              accessLegacyFull: currentAccessMode({ full: true }),
              pollDisconnected,
              pollConnected,
            };
            process.stdout.write(JSON.stringify(out));
            """,
        ])
        proc = subprocess.run([node, "-e", harness], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout)
        for field in ("boardSummary", "boardQuestion", "boardTasks", "patches", "skills"):
            self.assertNotIn("<script>", out[field], f"Unescaped <script> in {field}")
            self.assertIn("&lt;script&gt;", out[field], f"Expected escaped payload in {field}")
            self.assertNotIn('" onmouseover="', out[field], f"Unescaped quote attribute injection in {field}")
        self.assertIn("Approve &amp; Apply", out["patches"])
        self.assertIn("data-patch-reject=", out["patches"])
        self.assertIn("1 file (+5 -2)", out["badgeText"])
        self.assertEqual(out["accessApprove"], "approve_writes")
        self.assertEqual(out["accessLegacyFull"], "full")
        self.assertEqual(out["pollDisconnected"], 2500)
        self.assertEqual(out["pollConnected"], 15000)

    @unittest.skipUnless(shutil.which("node"), "Node.js required to verify poll() and AskUserQuestion runtime behavior")
    def test_poll_etag_recursion_and_question_form_clearing(self):
        html = INDEX_PATH.read_text(encoding="utf-8")
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        self.assertEqual(len(scripts), 1)
        js = scripts[0]

        harness = "\n".join([
            _extract_js_fn(js, "esc"),
            _extract_js_fn(js, "safeStatusClass"),
            _extract_js_fn(js, "renderBoard"),
            _extract_js_fn(js, "nextPollDelay"),
            _extract_js_fn(js, "poll"),
            """
            const NAMES = { claude: "Claude", gpt: "GPT" };
            const TOKEN = "tok-123";
            const SSE_HEARTBEAT_MS = 15000;
            const document = { hidden: false, querySelector(){ return null; } };
            let chatId = null, since = 0, REV = null, VERIFIABLE_SEQS = [], selectedTraceMsg = null;
            let LAST_DRAFTS = {}, TEAM_BOARD = null, PATCHES = [], PANEL = null, JUMP = null;
            let lastBoardJson = "", lastPatchesJson = "", lastBoardQuestionKey = "", lastPanelJson = "";
            let polling = false, pollTimer = null, busy = false, stateEtag = "", sseConnected = true, refreshQueued = false;
            const addedMsgs = [], apiCalls = [], fetchLog = [];
            let lineupRenders = 0, patchRenders = 0, notifyCount = 0, kickCount = 0;

            function makeEl(){
              return { innerHTML: "", textContent: "", className: "", hidden: false, scrollTop: 42, firstChild: { nodeValue: "" }, classList: { toggle(){}, add(){}, remove(){} }, querySelectorAll(){ return []; } };
            }
            const formObj = { onsubmit: null };
            const inputObj = { value: "Use port 8765", focus(){} };
            const submitObj = { disabled: false };
            const els = {
              list: makeEl(),
              main: makeEl(),
              title: makeEl(),
              boardStatusPill: makeEl(),
              boardSummary: makeEl(),
              boardQuestionWrap: makeEl(),
              boardTasksList: makeEl(),
              boardAnswerForm: formObj,
              boardAnswerInput: inputObj,
              boardAnswerSubmit: submitObj,
            };
            const $ = id => els[id] || null;
            function syncBoardBadges(){}
            function renderPatches(){ patchRenders++; }
            function syncMessagePatchBadges(){}
            function renderLineup(){ lineupRenders++; }
            function renderPicker(){}
            function renderBrief(){}
            function setDrafts(){}
            function renderQueued(){}
            function renderActivity(){}
            function setBusy(b){ busy = b; }
            function showEmpty(){}
            function nearBottom(){ return false; }
            function toBottom(){}
            function lockScreen(){ throw new Error("unexpected lockScreen"); }
            function toast(){}
            function notifyTurnStarted(){ notifyCount++; }
            function kick(){ kickCount++; }
            function schedulePoll(){}
            function addMsg(m){ addedMsgs.push(m); }
            async function api(method, path, body){
              apiCalls.push({ method, path, body });
              return { ok: true, board: { status: "running", tasks: [], pending_question: null } };
            }

            let serverState = {
              etag: '"etag-c1-r1"',
              payload: {
                chat_id: "c1", title: "Chat 1", seq: 1, rev: 1, busy: false, job: "", typing: [],
                messages: [{ seq: 1, role: "gpt", kind: "msg", text: "hello" }],
                panel: { order: ["gpt"], agents: { gpt: { enabled: true } }, access_mode: "read_only", full: false },
                team_board: {
                  status: "waiting_user", task: "Deploy", calls: 1, verified: false,
                  pending_question: { task_id: "t2", agent: "claude", question: "Which port?" },
                  tasks: [{ id: "t2", title: "Pick port", agent: "claude", status: "waiting_user", depends_on: [] }],
                },
                patches: [{ id: "p1", status: "pending_approval" }],
                drafts: {}, queued: [], goal: "",
              },
            };

            globalThis.fetch = async (url, opts) => {
              const inm = (opts && opts.headers && opts.headers["If-None-Match"]) || "";
              fetchLog.push({ url, inm });
              if (inm && inm === serverState.etag){
                return { status: 304, ok: false, headers: { get(){ return serverState.etag; } } };
              }
              return {
                status: 200, ok: true,
                headers: { get(k){ return k.toLowerCase() === "etag" ? serverState.etag : ""; } },
                json: async () => JSON.parse(JSON.stringify(serverState.payload)),
              };
            };

            (async () => {
              // 1. Initial load: first poll sees chatId null -> recurses WITHOUT stale ETag, renders state & question form
              await poll();
              const afterInit = {
                msgs: addedMsgs.length,
                panelLoaded: !!PANEL,
                lineupRenders,
                patchRenders,
                etag: stateEtag,
                hasForm: els.boardQuestionWrap.innerHTML.includes('id="boardAnswerForm"'),
                secondInm: fetchLog[1] ? fetchLog[1].inm : "missing",
              };

              // 2. Submit AskUserQuestion form: must clear boardQuestionWrap via renderBoard()
              await formObj.onsubmit({ preventDefault(){} });
              const afterSubmit = {
                apiCalls: apiCalls.slice(),
                questionCleared: els.boardQuestionWrap.innerHTML === "",
                lastKey: lastBoardQuestionKey,
                notifyCount,
                kickCount,
              };

              // 3. Re-render a pending question, then switch to chat c2 with team_board: null
              TEAM_BOARD = {
                status: "waiting_user", task: "Old", calls: 1,
                pending_question: { task_id: "t9", agent: "claude", question: "Old Q?" },
                tasks: [],
              };
              renderBoard();
              const hadOldForm = els.boardQuestionWrap.innerHTML.includes("Old Q?");
              serverState = {
                etag: '"etag-c2-r1"',
                payload: {
                  chat_id: "c2", title: "Chat 2", seq: 0, rev: 1, busy: false, job: "", typing: [],
                  messages: [],
                  panel: { order: ["gpt"], agents: { gpt: { enabled: true } }, access_mode: "read_only", full: false },
                  team_board: null, patches: [], drafts: {}, queued: [], goal: "",
                },
              };
              await poll();
              const afterSwitch = {
                chatId,
                hadOldForm,
                questionClearedOnSwitch: els.boardQuestionWrap.innerHTML === "",
                etag: stateEtag,
              };

              // 4. In-place rev bump while since === 0: must clear ETag and redraw without 304 stall
              serverState = {
                etag: '"etag-c2-r2"',
                payload: {
                  chat_id: "c2", title: "Chat 2", seq: 1, rev: 2, busy: false, job: "", typing: [],
                  messages: [{ seq: 1, role: "claude", kind: "msg", text: "retried" }],
                  panel: { order: ["gpt"], agents: { gpt: { enabled: true } }, access_mode: "read_only", full: false },
                  team_board: null, patches: [], drafts: {}, queued: [], goal: "",
                },
              };
              const beforeRevLen = fetchLog.length;
              await poll();
              const afterRev = {
                rev: REV,
                msgs: addedMsgs.map(m => m.text),
                revRecurseInm: fetchLog[beforeRevLen + 1] ? fetchLog[beforeRevLen + 1].inm : "missing",
                etag: stateEtag,
              };

              process.stdout.write(JSON.stringify({ afterInit, afterSubmit, afterSwitch, afterRev }));
            })().catch(err => { console.error(err); process.exit(1); });
            """,
        ])
        proc = subprocess.run([shutil.which("node"), "-e", harness], capture_output=True, text=True, check=True)
        out = json.loads(proc.stdout)

        # Bug 1 regression checks (initial load & rev redraw must never stall on stale 304)
        self.assertEqual(out["afterInit"]["secondInm"], "")
        self.assertEqual(out["afterInit"]["msgs"], 1)
        self.assertTrue(out["afterInit"]["panelLoaded"])
        self.assertEqual(out["afterInit"]["lineupRenders"], 1)
        self.assertEqual(out["afterInit"]["patchRenders"], 1)
        self.assertTrue(out["afterInit"]["hasForm"])
        self.assertEqual(out["afterInit"]["etag"], '"etag-c1-r1"')

        self.assertEqual(out["afterRev"]["rev"], 2)
        self.assertEqual(out["afterRev"]["revRecurseInm"], "")
        self.assertEqual(out["afterRev"]["msgs"], ["hello", "retried"])
        self.assertEqual(out["afterRev"]["etag"], '"etag-c2-r2"')

        # Bug 2 regression checks (AskUserQuestion form clears on submit & on chat switch)
        self.assertEqual(len(out["afterSubmit"]["apiCalls"]), 1)
        self.assertEqual(out["afterSubmit"]["apiCalls"][0]["path"], "/api/team/board/answer")
        self.assertEqual(out["afterSubmit"]["apiCalls"][0]["body"], {"task_id": "t2", "answer": "Use port 8765"})
        self.assertTrue(out["afterSubmit"]["questionCleared"])
        self.assertEqual(out["afterSubmit"]["lastKey"], "")
        self.assertEqual(out["afterSubmit"]["notifyCount"], 1)
        self.assertEqual(out["afterSubmit"]["kickCount"], 1)

        self.assertTrue(out["afterSwitch"]["hadOldForm"])
        self.assertEqual(out["afterSwitch"]["chatId"], "c2")
        self.assertTrue(out["afterSwitch"]["questionClearedOnSwitch"])
        self.assertEqual(out["afterSwitch"]["etag"], '"etag-c2-r1"')
