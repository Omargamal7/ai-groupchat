#!/usr/bin/env python3
"""
AI Group Chat — you + GPT + Gemini + Claude in one thread, each running on YOUR subscription.

  GPT    -> OpenAI Codex CLI   (`codex exec`)  signed in with your ChatGPT plan
  Gemini -> Antigravity CLI    (`agy -p`)      signed in with your Google AI Pro account
  Claude -> Claude Code CLI    (`claude -p`)   signed in with your Claude plan

Every thread has its own lineup: which AIs are in it, which model/version each uses,
its reasoning effort, the speaking order, and the mode:
  Normal - chat assistants, like the web/desktop apps (coding-agent prompts replaced, no file/shell tools)
  CLI    - the coding agents as each CLI ships them, with read-only access to a folder you choose

No API keys. The app strips API-key environment variables before launching each CLI so the
CLI uses the account you signed in with. Python 3.9+, standard library only.

Run:   python3 groupchat.py                  -> prints http://127.0.0.1:8765/?t=<token>
       python3 groupchat.py --host 0.0.0.0   (open it from your phone on the same Wi-Fi)
"""

import argparse
import copy
import json
import os
import random
import re
import secrets
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "1.7.0"

APP_DIR = Path(os.environ.get("AI_GROUPCHAT_HOME", str(Path.home() / ".ai-groupchat")))
CHATS_DIR = APP_DIR / "chats"
WORK_DIR = APP_DIR / "workdir"   # empty folder the CLIs run in (no project files to poke at)
TMP_DIR = APP_DIR / "tmp"
UPLOADS_DIR = APP_DIR / "uploads"
CONFIG_PATH = APP_DIR / "config.json"
MEMORY_PATH = APP_DIR / "memory.md"
MEMORY_MAX = 20000
BLINDTESTS_PATH = APP_DIR / "blindtests.json"   # votes from blind A/B tests

MEMO_MIN_BACKLOG = 3000           # characters of dropped history before the thread summary is updated
MEMO_MAX_INPUT = 30000            # most characters of dropped history folded into one summary update

MAX_UPLOAD = 25 * 1024 * 1024     # bytes per file
MAX_ATTACH_PER_MSG = 6
INLINE_TEXT_MAX = 40000           # characters of a text/PDF attachment pasted into the prompt
MAX_IMAGES_PER_CALL = 4

AGENT_IDS = ["gpt", "gemini", "claude"]
AGENT_META = {
    "gpt":    {"name": "GPT",    "cli": "codex",  "company": "OpenAI",    "via": "Codex CLI · ChatGPT plan"},
    "gemini": {"name": "Gemini", "cli": "agy",    "company": "Google",    "via": "Antigravity CLI · Google AI Pro"},
    "claude": {"name": "Claude", "cli": "claude", "company": "Anthropic", "via": "Claude Code · Claude plan"},
}

# Environment variables that would switch a CLI from your subscription login to API billing.
API_KEY_ENV = {
    "gpt":    ["OPENAI_API_KEY", "CODEX_API_KEY"],
    "gemini": ["GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_APPLICATION_CREDENTIALS"],
    "claude": ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"],
}

# Effort levels each CLI documents (Codex levels come per-model from its own catalog).
EFFORTS = {
    "gpt":    ["low", "medium", "high", "xhigh", "max"],      # fallback if `codex debug models` is unavailable
    "gemini": ["low", "medium", "high", "xhigh", "max"],      # agy --effort (from `agy --help`, v1.3.0)
    "claude": ["low", "medium", "high", "xhigh", "max"],      # claude --effort (Claude Code model-config docs)
}

# Claude Code has no "list models" command; these are the documented --model aliases and full names.
CLAUDE_MODELS = [
    {"id": "opus",   "label": "Opus (latest)",   "description": "Alias: latest Opus"},
    {"id": "sonnet", "label": "Sonnet (latest)", "description": "Alias: latest Sonnet"},
    {"id": "haiku",  "label": "Haiku (latest)",  "description": "Alias: fast Haiku"},
    {"id": "fable",  "label": "Fable",           "description": "Docs: Fable usage can bill to usage credits instead of plan limits"},
    {"id": "claude-opus-5-5",   "label": "Claude Opus 5.5",   "description": "Pinned version"},
    {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5", "description": "Pinned version"},
    {"id": "claude-haiku-5-5",  "label": "Claude Haiku 5.5",  "description": "Pinned version"},
    {"id": "claude-fable-5-1",  "label": "Claude Fable 5.1",  "description": "Pinned version · may bill usage credits"},
]

MENTION_ALIASES = {
    "gpt": "gpt", "chatgpt": "gpt", "openai": "gpt", "codex": "gpt",
    "gemini": "gemini", "google": "gemini", "agy": "gemini",
    "claude": "claude", "anthropic": "claude",
    "all": "all", "everyone": "all",
}
MENTION_RE = re.compile(r"@(" + "|".join(sorted(MENTION_ALIASES, key=len, reverse=True)) + r")\b", re.I)

STYLES = {
    "concise":  "Keep it short, like a real group chat: usually 1-4 sentences. Go longer only when the question truly needs it.",
    "normal":   "Answer at a natural length for a chat conversation.",
    "detailed": "Give thorough, well-structured answers when the topic benefits from it.",
}

# Two ways each AI can run in a thread:
#   normal - general chat assistant, like the web/desktop apps (coding-agent prompt replaced, no file/shell tools)
#   cli    - coding agent with READ-ONLY access to a folder you choose
# Neither mode can change files or run commands; that is enforced per CLI, not just asked for in the prompt.
MODES = ("normal", "cli")

NORMAL_BASE = {
    "gpt": "You are GPT, a helpful and knowledgeable general-purpose AI assistant made by OpenAI.",
    "gemini": "You are Gemini, a helpful and knowledgeable general-purpose AI assistant made by Google.",
    "claude": "You are Claude, a helpful and knowledgeable general-purpose AI assistant made by Anthropic.",
}
NORMAL_COMMON = (
    "You are chatting with people in a conversational app, the way the consumer chat apps work. "
    "You are not a coding agent and you are not working on a codebase. Be clear, direct and friendly, and use "
    "Markdown only when it helps. Do not run shell commands or change files; only open files the user attached "
    "to the chat. If someone asks for code, just write it in your reply."
)
WEB_ON = "When a question depends on current or fast-changing information, search the web and say what you found."
WEB_OFF = "You have no web access in this chat; say so when a question needs up-to-date information."

# Antigravity custom agents with an explicit tools whitelist. Your own agy settings may auto-approve everything
# (toolPermission: always-proceed), so the whitelist is what keeps Gemini read-only. Tool names were read from
# agy 1.3.0's own `init` event; the whitelist was verified on a device with always-proceed settings.
AGY_AGENTS_DIR = Path.home() / ".gemini" / "config" / "agents"     # documented global location
GEMINI_AGENTS = {
    "normal": ("groupchat-normal", ["search_web", "read_url_content", "view_file"]),
    "cli":    ("groupchat-cli", ["view_file", "list_dir", "grep_search", "find_by_name", "search_web", "read_url_content"]),
}
GEMINI_BENIGN_TOOLS = {"manage_task", "finish", "ask_question", "wait", "wait_5_seconds", "list_permissions"}

DEFAULT_PANEL = {
    "order": ["gpt", "gemini", "claude"],
    "agents": {a: {"enabled": True, "model": "", "effort": "", "mode": "normal", "web": True} for a in AGENT_IDS},
    "workdir": "",   # folder the CLI-mode agents can read (blank = empty sandbox folder)
    "full": False,   # Full access: all three may run commands and edit files on this device
}

DEFAULT_CONFIG = {
    "user_name": "Omar",
    "bins": {a: "" for a in AGENT_IDS},   # custom CLI paths (blank = find on PATH)
    "mode": "sequential",                 # sequential: each AI sees the replies before it; parallel: independent
    "style": "concise",
    "timeout_sec": 300,
    "memory_on": True,                    # send the shared memory file with every reply
    "memory_keywords": ["school", "exam", "homework", "teacher", "lesson", "study", "grade", "kids", "kid", "child", "children", "son", "sons", "murad", "gamal", "autism", "toddle", "mls", "tutor", "learning", "مدرسة", "امتحان", "واجب"],
    "history_chars": 16000,               # newest part of the chat sent to each AI
    "discuss_rounds": 1,                  # Keep discussing: rounds per click (0 = until Stop)
    "summary_agent": "claude",            # who writes "Sum up"
    "memo_agent": "claude",               # who summarizes the older part of long threads ("off" = just drop it)
    "token": "",
    "current_chat": "",
}

IS_WIN = os.name == "nt"


# ----------------------------------------------------------------------------- storage helpers

def atomic_write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_config() -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            saved = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            for k, v in saved.items():
                if k == "bins" and isinstance(v, dict):
                    cfg["bins"].update({a: str(v.get(a, "")) for a in AGENT_IDS})
                elif k in cfg:
                    cfg[k] = v
        except (OSError, ValueError) as e:
            print(f"[warn] could not read {CONFIG_PATH}: {e} - using defaults", file=sys.stderr)
    if not cfg.get("token"):
        cfg["token"] = secrets.token_urlsafe(18)
    atomic_write_json(CONFIG_PATH, cfg)
    return cfg


def clean_panel(p) -> dict:
    out = copy.deepcopy(DEFAULT_PANEL)
    if not isinstance(p, dict):
        return out
    order = [a for a in (p.get("order") or []) if a in AGENT_IDS]
    out["order"] = order + [a for a in AGENT_IDS if a not in order]
    for a in AGENT_IDS:
        src = (p.get("agents") or {}).get(a)
        if isinstance(src, dict):
            out["agents"][a]["enabled"] = bool(src.get("enabled", True))
            out["agents"][a]["model"] = str(src.get("model") or "").strip()[:120]
            out["agents"][a]["effort"] = str(src.get("effort") or "").strip()[:20]
            out["agents"][a]["mode"] = src.get("mode") if src.get("mode") in MODES else "normal"
            out["agents"][a]["web"] = bool(src.get("web", True))
    out["workdir"] = str(p.get("workdir") or "").strip()[:500]
    out["full"] = bool(p.get("full", False))
    return out


BRIEF_MAX = 1000   # Goal / Steering: one line each


def clean_brief(v) -> str:
    """Goal / Steering value: a string on one line (whitespace collapsed), at most BRIEF_MAX characters."""
    return re.sub(r"\s+", " ", v if isinstance(v, str) else "").strip()[:BRIEF_MAX]


def write_support_files():
    """Codex normal-mode base instructions and the two read-only Antigravity agents."""
    pdir = APP_DIR / "prompts"
    pdir.mkdir(parents=True, exist_ok=True)
    for web, line in (("web", WEB_ON), ("noweb", WEB_OFF)):
        (pdir / f"gpt-normal-{web}.md").write_text(f"{NORMAL_BASE['gpt']}\n{NORMAL_COMMON}\n{line}\n", encoding="utf-8")
    bodies = {
        "normal": f"{NORMAL_BASE['gemini']}\n{NORMAL_COMMON}\n{WEB_ON}\n",
        "cli": ("You are Gemini, an AI coding assistant made by Google, taking part in a group chat. You can inspect the "
                "user's folder read-only (view_file, list_dir, grep_search, find_by_name) and search the web. You cannot "
                "change files or run commands.\n"),
    }
    for mode, (name, tools) in GEMINI_AGENTS.items():
        adir = AGY_AGENTS_DIR / name
        adir.mkdir(parents=True, exist_ok=True)
        (adir / "agent.md").write_text(
            "---\n"
            f"name: {name}\n"
            f"description: AI Group Chat {mode}-mode agent (read-only tools only; created by ai-groupchat).\n"
            f"tools: [{', '.join(tools)}]\n"
            "mainAgent: true\n"
            "subagent: false\n"
            "model: inherit\n"
            "---\n" + bodies[mode], encoding="utf-8")
    old = WORK_DIR / ".agents" / "agents" / "groupchat-normal"      # v1.2 put an unrestricted copy here
    if (old / "agent.md").exists():
        (old / "agent.md").unlink()
        for d in (old, old.parent, old.parent.parent):
            try:
                d.rmdir()
            except OSError:
                break


def gpt_instructions_file(web: bool) -> str:
    return str(APP_DIR / "prompts" / f"gpt-normal-{'web' if web else 'noweb'}.md")


class Chat:
    def __init__(self, chat_id=None, panel=None):
        self.id = chat_id or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.title = ""
        self.created = time.time()
        self.messages = []
        self.seq = 0
        self.panel = clean_panel(panel)
        self.rev = 0      # bumped when an existing message changes (retry, vote) so the UI redraws the thread
        self.memo = {}    # {"upto": seq, "text": ...}: summary of older messages that no longer fit the history
        self.goal = ""      # what we are building or solving right now (sent with every turn, outside the history cap)
        self.steering = ""  # how the AIs should behave or coordinate right now (optional)

    def find(self, seq):
        for m in self.messages:
            if m.get("seq") == seq:
                return m
        return None

    @property
    def path(self) -> Path:
        return CHATS_DIR / f"{self.id}.json"

    def add(self, role, text, kind="msg", meta=None, save=True) -> dict:
        self.seq += 1
        m = {"seq": self.seq, "role": role, "kind": kind, "text": text, "ts": time.time(), "meta": meta or {}}
        self.messages.append(m)
        if not self.title and role == "user" and kind == "msg":
            self.title = re.sub(r"\s+", " ", text).strip()[:70]
        if save:
            self.save()
        return m

    def save(self) -> None:
        atomic_write_json(self.path, {"id": self.id, "title": self.title, "created": self.created,
                                      "seq": self.seq, "rev": self.rev, "memo": self.memo,
                                      "goal": self.goal, "steering": self.steering,
                                      "panel": self.panel, "messages": self.messages})

    @classmethod
    def load(cls, chat_id):
        if not re.fullmatch(r"[\w-]+", chat_id or ""):
            return None
        p = CHATS_DIR / f"{chat_id}.json"
        if not p.exists():
            return None
        d = json.loads(p.read_text(encoding="utf-8"))
        c = cls(d["id"], d.get("panel"))
        c.title = d.get("title", "")
        c.created = d.get("created", time.time())
        c.messages = d.get("messages", [])
        c.seq = d.get("seq", len(c.messages))
        c.rev = int(d.get("rev") or 0)
        c.memo = d.get("memo") if isinstance(d.get("memo"), dict) else {}
        c.goal = clean_brief(d.get("goal"))
        c.steering = clean_brief(d.get("steering"))
        return c


def list_chats():
    out = []
    for p in sorted(CHATS_DIR.glob("*.json"), reverse=True):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out.append({"id": d["id"], "title": d.get("title") or "(empty chat)",
                        "created": d.get("created"), "count": len(d.get("messages", []))})
        except (OSError, ValueError, KeyError):
            continue
    return out


def _snippet(text, i, n, before=60, after=90):
    s, e = max(0, i - before), min(len(text), i + n + after)
    return ("…" if s else "") + re.sub(r"\s+", " ", text[s:e]).strip() + ("…" if e < len(text) else "")


def search_chats(query, limit=50):
    """Case-insensitive text search over every thread: titles, messages, blind-test answers, attachment names."""
    q = (query or "").strip().lower()
    if len(q) < 2:
        return []
    hits = []
    for p in sorted(CHATS_DIR.glob("*.json"), reverse=True):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        title = d.get("title") or "(empty chat)"
        base = {"chat": d.get("id"), "title": title}
        found = False
        for m in d.get("messages", []):
            texts = [m.get("text") or ""]
            texts += [v.get("text") or "" for v in (m.get("meta") or {}).get("variants") or []]
            texts += [a.get("name") or "" for a in m.get("attachments") or []]
            for t in texts:
                i = t.lower().find(q)
                if i >= 0:
                    hits.append(dict(base, seq=m.get("seq"), role=m.get("role"), ts=m.get("ts"),
                                     snippet=_snippet(t, i, len(q))))
                    found = True
                    break
            if len(hits) >= limit:
                return hits
        if not found and q in title.lower():
            hits.append(dict(base, seq=None, role="title", ts=d.get("created"), snippet=title))
            if len(hits) >= limit:
                return hits
    return hits


# ----------------------------------------------------------------------------- CLI plumbing

def resolve_bin(aid: str, cfg: dict):
    custom = (cfg.get("bins", {}).get(aid) or "").strip()
    if custom:
        p = os.path.expanduser(custom)
        return p if (os.path.isfile(p) or shutil.which(p)) else None
    name = AGENT_META[aid]["cli"]
    if aid == "gpt":
        # Termux: prefer the codex-termux wrapper (starts its proxy, sets SSL_CERT_FILE, runs the right binary)
        wrap = shutil.which("codex-termux") or str(Path.home() / ".local" / "bin" / "codex-termux")
        if os.path.isfile(wrap):
            return wrap
    found = shutil.which(name)
    if not found:
        cand = Path.home() / ".local" / "bin" / (name + (".exe" if IS_WIN else ""))
        if cand.exists():
            found = str(cand)
    return found


def child_env(aid: str) -> dict:
    env = os.environ.copy()
    for k in API_KEY_ENV[aid]:
        env.pop(k, None)
    env["NO_COLOR"] = "1"
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = env.get("PATH", "") + os.pathsep + local_bin
    return env


def quick_run(aid, args, timeout=45):
    """Short helper for status / version / model-list commands."""
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                          env=child_env(aid), cwd=str(WORK_DIR), encoding="utf-8", errors="replace")


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def tail(text: str, n=4) -> str:
    lines = [l for l in (text or "").splitlines() if l.strip()]
    return "\n".join(lines[-n:])


def last_json(text):
    """Return the last JSON object printed on stdout (the CLIs print one envelope)."""
    for line in reversed((text or "").strip().splitlines()):
        try:
            v = json.loads(line)
            if isinstance(v, dict):
                return v
        except ValueError:
            continue
    try:
        v = json.loads(text)
        return v if isinstance(v, dict) else None
    except ValueError:
        return None


class Runner:
    """Runs the CLI calls, streams their stdout line by line, and lets the UI cancel them."""

    def __init__(self):
        self.procs = {}
        self.lock = threading.Lock()
        self.cancel = threading.Event()

    def call(self, aid, cmd, stdin_text, timeout, cwd, on_line=None):
        kw = dict(stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(cwd), env=child_env(aid),
                  text=True, encoding="utf-8", errors="replace", bufsize=1)
        if IS_WIN:
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **kw)
        except OSError as e:
            return {"rc": None, "out": "", "err": f"Could not start {cmd[0]}: {e}", "timed_out": False, "aborted": ""}
        with self.lock:
            self.procs[aid] = proc
        err_buf, out_lines, aborted = [], [], [""]
        timed_out = threading.Event()

        def read_err():
            for chunk in iter(lambda: proc.stderr.read(4096), ""):
                err_buf.append(chunk)

        def feed():
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

        te = threading.Thread(target=read_err, daemon=True)
        te.start()
        if stdin_text is not None:
            threading.Thread(target=feed, daemon=True).start()
        timer = threading.Timer(timeout, lambda: (timed_out.set(), kill_tree(proc)))
        timer.daemon = True
        timer.start()
        try:
            for line in proc.stdout:
                out_lines.append(line)
                if on_line:
                    try:
                        verdict = on_line(line)
                    except Exception:          # a bad event line must never kill the run
                        verdict = None
                    if verdict:                # handler returned a reason to abort (safety guard)
                        aborted[0] = str(verdict)
                        kill_tree(proc)
                        break
        finally:
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                kill_tree(proc)
                proc.wait()
            timer.cancel()
            te.join(timeout=5)
            with self.lock:
                self.procs.pop(aid, None)
        return {"rc": proc.returncode, "out": "".join(out_lines), "err": "".join(err_buf),
                "timed_out": timed_out.is_set(), "aborted": aborted[0]}

    def stop_all(self):
        self.cancel.set()
        with self.lock:
            procs = list(self.procs.values())
        for p in procs:
            kill_tree(p)


class Draft:
    """Live text/status of one AI's reply while it streams (read by the UI through /api/state)."""

    def __init__(self, app, aid):
        self.app, self.aid, self.text = app, aid, ""

    def _set(self, **kw):
        with self.app.state_lock:
            d = self.app.drafts.get(self.aid)
            if d is not None:
                d.update(kw)

    def append(self, t):
        self.text += t
        self._set(text=self.text, status="")

    def replace(self, t):
        self.text = t
        self._set(text=t, status="")

    def status(self, s):
        self._set(status=s)


class QuietDraft:
    """Draft for background jobs: keeps the text but shows nothing in the UI."""

    def __init__(self):
        self.text = ""

    def append(self, t):
        self.text += t

    def replace(self, t):
        self.text = t

    def status(self, s):
        pass


def _json_line(line):
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        v = json.loads(line)
        return v if isinstance(v, dict) else None
    except ValueError:
        return None


CODEX_STATUS = {"reasoning": "thinking", "web_search": "searching the web", "command_execution": "trying a command",
                "mcp_tool_call": "using a tool", "file_change": "trying to edit a file", "todo_list": "planning"}


def run_gpt(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    fd, last_path = tempfile.mkstemp(dir=str(TMP_DIR), prefix="codex-last-", suffix=".txt")
    os.close(fd)
    cmd = [binp, "exec"]
    for img in att["images"]:
        cmd += ["-i", img]          # each value is followed by a flag, so `-i`'s multi-value parsing stops there
    cmd += ["--json", "--skip-git-repo-check", "--ephemeral"] + (
        ["--dangerously-bypass-approvals-and-sandbox"] if sel.get("full") else ["--sandbox", "read-only"]) + [
            "--color", "never", "-C", str(cwd), "-o", last_path]
    if sel["model"]:
        cmd += ["-m", sel["model"]]
    if sel["effort"]:
        cmd += ["-c", f'model_reasoning_effort="{sel["effort"]}"']
    cmd += ["-c", 'web_search="live"' if sel["web"] else 'web_search="disabled"']
    if sel["mode"] == "normal" and not sel.get("full"):
        # replace Codex's built-in coding-agent instructions with a plain chat-assistant prompt
        cmd += ["-c", "model_instructions_file=" + json.dumps(gpt_instructions_file(sel["web"]))]
    cmd.append("-")  # prompt comes from stdin
    errors = []

    def on_line(line):
        ev = _json_line(line)
        if not ev:
            return None
        t = ev.get("type", "")
        item = ev.get("item") or {}
        if t == "item.started" and item.get("type") in CODEX_STATUS:
            draft.status(CODEX_STATUS[item["type"]])
        elif t == "item.completed" and item.get("type") == "agent_message" and item.get("text"):
            draft.replace(item["text"])     # Codex sends whole messages, not token deltas
        elif t == "turn.failed":
            errors.append(str((ev.get("error") or {}).get("message") or ev))
        elif t == "error":
            errors.append(str(ev.get("message") or ev))
        return None

    r = runner.call("gpt", cmd, rules + "\n\n" + convo, timeout, cwd, on_line)
    try:
        text = Path(last_path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        text = ""
    finally:
        try:
            os.remove(last_path)
        except OSError:
            pass
    text = text or draft.text.strip()
    meta = {k: sel[k] for k in ("model", "effort") if sel[k]}
    if r["rc"] == 0 and text:
        return {"ok": True, "text": text, "meta": meta}
    errs = errors or [l.strip() for l in r["err"].splitlines() if "ERROR" in l]
    detail = errs[-1] if errs else tail(r["err"] or r["out"])
    if "Not logged in" in (r["err"] + r["out"]) or "401" in detail:
        detail += "\n→ Sign in once:  codex   (choose “Sign in with ChatGPT”)"
    return {"ok": False, "error": detail or f"codex exited with code {r['rc']}", "timed_out": r["timed_out"], "meta": meta}


def run_gemini(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
    agent, allowed = GEMINI_AGENTS[sel["mode"]]
    ok_tools = set(allowed) | GEMINI_BENIGN_TOOLS
    full = sel.get("full")
    cmd = [binp, "--output-format", "stream-json"] + (["--dangerously-skip-permissions"] if full else ["--agent", agent])
    for d in att["dirs"]:
        cmd += ["--add-dir", d]
    if sel["model"]:
        cmd += ["--model", sel["model"]]
    if sel["effort"]:
        cmd += ["--effort", sel["effort"]]
    cmd += ["-p", rules + "\n\n" + convo]   # agy takes the prompt from -p; stdin stays closed
    result = {}

    def on_line(line):
        ev = _json_line(line)
        if not ev:
            return None
        kind = ev.get("event")
        if kind == "init":
            got = (ev.get("init") or {}).get("agent")
            if not full and got != agent:   # never run Antigravity's unrestricted default agent
                return f"Antigravity started agent {got!r} instead of the read-only {agent!r}; stopped for safety."
        elif kind == "step_update":
            st = ev.get("step_update") or {}
            tool = st.get("tool_name")
            if tool and not full and tool not in ok_tools:
                return f"Gemini tried to use `{tool}`, which isn't on the read-only whitelist; stopped for safety."
            if tool:
                draft.status(f"using {tool}")
            if st.get("step_type") == "agent_response" and st.get("text_delta"):
                draft.append(st["text_delta"])
        elif kind == "result":
            result.update(ev.get("result") or {})
        return None

    r = runner.call("gemini", cmd, None, timeout, cwd, on_line)
    meta = {k: sel[k] for k in ("model", "effort") if sel[k]}
    if r["aborted"]:
        return {"ok": False, "error": r["aborted"], "timed_out": False, "meta": meta}
    text = (result.get("response") or "").strip()
    if r["rc"] == 0 and str(result.get("status", "")).upper() == "SUCCESS" and text and not result.get("finished_reason"):
        return {"ok": True, "text": text, "meta": meta}
    detail = result.get("error") or result.get("finished_reason") or tail(r["err"] or r["out"]) or f"agy exited with code {r['rc']}"
    low = (str(detail) + r["err"]).lower()
    if "authentication required" in low:
        detail = f"{detail}\n→ Sign in once:  cd {WORK_DIR} && agy   (sign in with your Google AI Pro account)"
    elif "agent" in low and ("not found" in low or "available agents" in low):
        detail = f"{detail}\n→ This agy build didn't load {AGY_AGENTS_DIR / agent / 'agent.md'}; update agy (`agy update`)."
    if text and str(result.get("status", "")).upper() != "SUCCESS":
        detail = f"{detail}\n(partial reply: {text[:300]})"
    return {"ok": False, "error": str(detail), "timed_out": r["timed_out"], "meta": meta}


def run_claude(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
    tools = ["Read", "Grep", "Glob"] if sel["mode"] == "cli" else []
    if att["dirs"] and "Read" not in tools:
        tools.append("Read")             # lets Claude open attached images/PDFs (Read shows images, reads PDFs)
    web = ["WebSearch", "WebFetch"] if sel["web"] else []
    cmd = [binp, "-p"]
    for d in att["dirs"]:
        cmd += ["--add-dir", d]          # variadic flag: always followed by another flag below
    cmd += ["--output-format", "stream-json", "--verbose", "--include-partial-messages",
            "--strict-mcp-config", "--no-session-persistence"]
    if sel.get("full"):
        cmd += ["--permission-mode", "bypassPermissions"]
    else:
        cmd += ["--permission-mode", "dontAsk", "--tools", ",".join(tools + web)]   # read-only whitelist
    if web:
        cmd += ["--allowedTools", ",".join(web)]       # web tools need approval; nothing else is pre-approved
    if sel["mode"] == "normal" and not sel.get("full"):
        system = f"{NORMAL_BASE['claude']}\n{NORMAL_COMMON}\n{WEB_ON if sel['web'] else WEB_OFF}\n\n{rules}"
        cmd += ["--system-prompt", system]
    else:
        cmd += ["--append-system-prompt", rules]
    if sel["model"]:
        cmd += ["--model", sel["model"]]
    if sel["effort"]:
        cmd += ["--effort", sel["effort"]]
    result = {}

    def on_line(line):
        ev = _json_line(line)
        if not ev:
            return None
        t = ev.get("type")
        if t == "stream_event":
            e = ev.get("event") or {}
            if e.get("type") == "content_block_delta" and (e.get("delta") or {}).get("type") == "text_delta":
                draft.append(e["delta"].get("text", ""))
            elif e.get("type") == "content_block_start" and (e.get("content_block") or {}).get("type") in ("tool_use", "server_tool_use"):
                draft.status("using " + str(e["content_block"].get("name", "a tool")))
        elif t == "result":
            result.update(ev)
        return None

    r = runner.call("claude", cmd, convo, timeout, cwd, on_line)
    meta = {"effort": sel["effort"]} if sel["effort"] else {}
    if result:
        text = (result.get("result") or "").strip()
        models = list((result.get("modelUsage") or {}).keys())
        if models:
            meta["model"] = models[0]
        elif sel["model"]:
            meta["model"] = sel["model"]
        if not result.get("is_error") and text:
            return {"ok": True, "text": text, "meta": meta}
        detail = text or tail(r["err"]) or "Claude returned an error."
        if any(s in detail.lower() for s in ("authentication", "not logged in", "/login")):
            detail += "\n→ Sign in once:  claude auth login   (use the Claude account that has your plan)"
        return {"ok": False, "error": detail, "timed_out": r["timed_out"], "meta": meta}
    return {"ok": False, "error": tail(r["err"] or r["out"]) or f"claude exited with code {r['rc']}",
            "timed_out": r["timed_out"], "meta": meta}


RUNNERS = {"gpt": run_gpt, "gemini": run_gemini, "claude": run_claude}


# ----------------------------------------------------------------------------- model catalogs

def parse_model_list(raw_text):
    """Parse `agy models --output-format json|stream-json`; tolerant of the exact shape."""
    items = None
    try:
        data = json.loads(raw_text)
        items = data
        if isinstance(data, dict):
            for k in ("models", "data", "items", "result"):
                if isinstance(data.get(k), list):
                    items = data[k]
                    break
    except ValueError:
        items = []
        for line in raw_text.splitlines():
            try:
                items.append(json.loads(line))
            except ValueError:
                continue
    out = []
    for it in items if isinstance(items, list) else []:
        if isinstance(it, str):
            out.append({"id": it, "label": it, "description": ""})
        elif isinstance(it, dict):
            mid = it.get("slug") or it.get("id") or it.get("model") or it.get("name")
            if mid:
                label = it.get("display_name") or it.get("displayName") or it.get("label") or it.get("name") or mid
                out.append({"id": str(mid), "label": str(label), "description": str(it.get("description") or "")})
    return out


def fetch_models(cfg):
    cat = {}
    # GPT: the Codex CLI's own catalog
    b = resolve_bin("gpt", cfg)
    entry = {"models": [], "efforts": EFFORTS["gpt"], "source": "", "error": ""}
    if b:
        try:
            r = quick_run("gpt", [b, "debug", "models"], timeout=60)
            d = json.loads(r.stdout)
            rows = [m for m in d.get("models", []) if isinstance(m, dict) and m.get("visibility", "list") == "list"]
            rows.sort(key=lambda m: m.get("priority", 999))
            for m in rows:
                entry["models"].append({
                    "id": m.get("slug"), "label": m.get("display_name") or m.get("slug"),
                    "description": m.get("description") or "",
                    "efforts": [x.get("effort") for x in m.get("supported_reasoning_levels", []) if x.get("effort")],
                    "default_effort": m.get("default_reasoning_level") or "",
                })
            entry["source"] = "codex debug models"
        except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError) as e:
            entry["error"] = f"could not read model list: {e}"
    else:
        entry["error"] = "codex not found"
    cat["gpt"] = entry
    # Gemini: Antigravity CLI's `agy models`
    b = resolve_bin("gemini", cfg)
    entry = {"models": [], "efforts": EFFORTS["gemini"], "source": "", "error": ""}
    if b:
        try:
            r = quick_run("gemini", [b, "models", "--output-format", "json"], timeout=60)
            entry["models"] = parse_model_list(r.stdout)
            if not entry["models"]:
                # older agy builds: plain "slug<TAB>Display name" lines
                r = quick_run("gemini", [b, "models"], timeout=60)
                for line in r.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) >= 2 and re.fullmatch(r"[\w.\-]+", parts[0].strip()):
                        entry["models"].append({"id": parts[0].strip(), "label": parts[1].strip(), "description": ""})
            entry["source"] = "agy models"
            if not entry["models"]:
                entry["error"] = tail(r.stderr) or "agy models returned nothing (sign in first?)"
        except (OSError, subprocess.TimeoutExpired) as e:
            entry["error"] = f"could not read model list: {e}"
    else:
        entry["error"] = "agy not found"
    cat["gemini"] = entry
    # Claude: documented aliases + pinned full names (no list command exists)
    cat["claude"] = {"models": CLAUDE_MODELS, "efforts": EFFORTS["claude"], "source": "Claude Code docs (aliases)", "error": ""}
    return cat


# ----------------------------------------------------------------------------- prompts

# ----------------------------------------------------------------------------- attachments

IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
               (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"))


def sniff(path: Path):
    """Return (kind, mime) from the file's first bytes: image | pdf | text | other."""
    with open(path, "rb") as f:
        head = f.read(4096)
    for magic, mime in IMAGE_MAGIC:
        if head.startswith(magic):
            return "image", mime
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image", "image/webp"
    if head.startswith(b"%PDF"):
        return "pdf", "application/pdf"
    if path.stat().st_size <= 2_000_000 and b"\x00" not in head:
        try:
            path.read_bytes().decode("utf-8")
            return "text", "text/plain; charset=utf-8"
        except UnicodeDecodeError:
            pass
    return "other", "application/octet-stream"


def chat_upload_dir(chat_id: str) -> Path:
    return UPLOADS_DIR / chat_id


def attachment_path(chat_id: str, a: dict) -> Path:
    p = (chat_upload_dir(chat_id) / a["file"]).resolve()
    if chat_upload_dir(chat_id).resolve() not in p.parents:
        raise ValueError("bad attachment path")
    return p


def extract_pdf_text(path: Path):
    """PDF → text with poppler's pdftotext when installed (Termux: pkg install poppler). Cached next to the file."""
    out = path.with_name(path.name + ".txt")
    if out.exists():
        return out.read_text(encoding="utf-8", errors="replace")
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "-layout", "-q", str(path), "-"], capture_output=True, timeout=90,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = r.stdout.decode("utf-8", errors="replace").strip()
    if r.returncode != 0 or not text:
        return None
    out.write_text(text, encoding="utf-8")
    return text


def describe_attachment(chat_id, a):
    """Prompt text for one attachment; the text of text files and PDFs is pasted in so every CLI can use it."""
    try:
        path = attachment_path(chat_id, a)
    except ValueError:
        return f"[attachment {a.get('name')} unavailable]", None
    name, kind = a.get("name", path.name), a.get("kind")
    if kind == "image":
        return f"[attached image: {name} — saved at {path}]", str(path)
    content = None
    if kind == "text":
        content = path.read_text(encoding="utf-8", errors="replace")
    elif kind == "pdf":
        content = extract_pdf_text(path)
    if content:
        cut = len(content) > INLINE_TEXT_MAX
        content = content[:INLINE_TEXT_MAX] + ("\n[… truncated …]" if cut else "")
        label = "PDF (text extracted)" if kind == "pdf" else "file"
        return f"[attached {label}: {name} — saved at {path}]\n<<<\n{content}\n>>>", None
    if kind == "pdf":
        return f"[attached PDF: {name} — saved at {path}; open it with your file-reading tool if you have one]", None
    return f"[attached file: {name} ({a.get('size', 0)} bytes) — saved at {path}]", None


MEM_STATE = {"kids": "auto"}     # per-message override: auto | on | off
MEM_ALWAYS_HEAD, MEM_KIDS_HEAD = "## ALWAYS", "## KIDS"


def read_memory() -> str:
    try:
        return MEMORY_PATH.read_text(encoding="utf-8")
    except OSError:
        return ""


def split_memory(text):
    """Return (always, kids) text. Lines before any heading count as ALWAYS."""
    always, kids = [], []
    cur = always
    for line in (text or "").splitlines():
        h = line.strip().upper()
        if h == MEM_ALWAYS_HEAD:
            cur = always
            continue
        if h == MEM_KIDS_HEAD:
            cur = kids
            continue
        cur.append(line)
    return "\n".join(always).strip(), "\n".join(kids).strip()


def memory_block(cfg, history, user):
    if cfg.get("memory_on") is False:
        return ""
    always, kids = split_memory(read_memory())
    last = ""
    for m in reversed(history or []):
        if m.get("role") == "user" and m.get("kind") == "msg":
            last = (m.get("text") or "").lower()
            break
    mode = MEM_STATE.get("kids", "auto")
    use_kids = mode == "on" or (mode == "auto" and any(
        str(k).strip().lower() in last for k in (cfg.get("memory_keywords") or []) if str(k).strip()))
    parts = [t for t in (always, kids if use_kids else "") if t]
    if not parts:
        return ""
    return (f"Background notes about {user} (saved by {user}). Use them only when they help the question; "
            "do not recite them or mention them unless asked.\n" + "\n\n".join(parts))


HISTORY_KINDS = ("msg", "summary", "compare", "files")   # kinds the AIs see (not errors, passes or notes)

# Changed-files notes: after a Full access turn, the app compares the working folder before and after (no AI call)
SNAP_MAX_ENTRIES = 5000
SNAP_SKIP_DIRS = {".git"}           # listed when created or deleted, but not walked into
FILES_NOTE_MAX = 30


def snapshot_dir(root):
    """lstat of everything under root (capped). path -> (is_dir, size, mtime_ns, ctime_ns, mode, inode) or None."""
    root = Path(root)
    entries, capped, stack = {}, False, [root]
    while stack and not capped:
        d = stack.pop()
        try:
            items = list(os.scandir(d))
        except OSError:
            if d != root:
                entries[os.path.relpath(d, root)] = None
            continue
        for e in items:
            if len(entries) >= SNAP_MAX_ENTRIES:
                capped = True
                break
            rel = os.path.relpath(e.path, root)
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                entries[rel] = None
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
            entries[rel] = (is_dir, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode, st.st_ino)
            if is_dir and e.name not in SNAP_SKIP_DIRS:
                stack.append(Path(e.path))
    return {"root": str(root), "entries": entries, "capped": capped}


def diff_snapshots(before, after):
    """{'created': [...], 'modified': [...], 'deleted': [...], 'unreadable': [...]} (folders only when created/deleted)."""
    b, a = before["entries"], after["entries"]
    out = {"created": [], "modified": [], "deleted": [], "unreadable": []}
    for p in sorted(set(b) | set(a)):
        if p not in b:
            out["unreadable" if a[p] is None else "created"].append(p + ("/" if a[p] and a[p][0] else ""))
        elif p not in a:
            out["deleted"].append(p + ("/" if b[p] and b[p][0] else ""))
        elif a[p] is None:
            if b[p] is not None:
                out["unreadable"].append(p)
        elif b[p] is None or (not a[p][0] and a[p] != b[p]) or (a[p][0] != b[p][0]):
            out["modified"].append(p)
    out["capped"] = before["capped"] or after["capped"]
    return out


def files_note(diff, root, who, outcome):
    """One line for the chat (and for the AIs' history), or "" when nothing changed."""
    parts, shown = [], 0
    for key, label in (("created", "created"), ("modified", "modified"), ("deleted", "deleted"), ("unreadable", "unreadable")):
        names = diff[key]
        if not names:
            continue
        take = names[:max(0, FILES_NOTE_MAX - shown)]
        shown += len(take)
        more = len(names) - len(take)
        parts.append(f"{label} " + ", ".join(take) + (f" (+{more} more)" if more else ""))
    if not parts:
        return ""
    end = {"ok": "", "pass": "", "error": " (the turn ended with an error)", "stopped": " (the turn was stopped)"}.get(outcome, "")
    cap = " Only the first 5000 entries were checked." if diff.get("capped") else ""
    return (f"Files changed in {root} during {who}'s turn{end}: " + "; ".join(parts) + "." + cap +
            " Only this folder is checked; changes elsewhere on the device aren't listed.")


def history_text(m):
    """Text of a message as the AIs see it. A blind test counts as the answer you picked (or the first good one)."""
    if m.get("kind") == "compare":
        meta = m.get("meta") or {}
        vs = meta.get("variants") or []
        vote = meta.get("vote")
        if isinstance(vote, int) and 0 <= vote < len(vs) and vs[vote].get("ok"):
            return vs[vote].get("text") or ""
        return next((v.get("text") or "" for v in vs if v.get("ok")), "")
    return m.get("text") or ""


def _hist_block(m, user_name, chat_id):
    who = user_name if m["role"] == "user" else AGENT_META.get(m["role"], {}).get("name", m["role"])
    if m.get("kind") == "files":
        who = "App note"
    if m.get("kind") == "summary":
        who += " (summary)"
    body = history_text(m).strip()
    imgs, has_att = [], False
    for a in m.get("attachments") or []:
        desc, img = describe_attachment(chat_id, a)
        body += ("\n" if body else "") + desc
        has_att = True
        if img:
            imgs.append(img)
    return f"[{who}]\n{body}", imgs, has_att


def _hist_window(msgs, user_name, chat_id, limit, stop_seq=0):
    """Newest-first blocks that fit `limit` characters, never going back past stop_seq.
    Returns (blocks newest first, images newest first, any attachments?, ran out of room?)."""
    blocks, imgs, has_att, used = [], [], False, 0
    for m in reversed(msgs):
        if m["seq"] <= stop_seq:
            break
        block, im, att = _hist_block(m, user_name, chat_id)
        if used + len(block) > limit and blocks:
            return blocks, imgs, has_att, True
        if used + len(block) > limit:
            block = block[: max(200, limit)] + " …"
        blocks.append(block)
        imgs.extend(im)
        has_att = has_att or att
        used += len(block) + 2
    return blocks, imgs, has_att, False


def _memo_head(memo):
    return "[Summary of the earlier part of this chat]\n" + (memo.get("text") or "").strip()


def render_history(messages, user_name, budget, chat_id=None, memo=None):
    """The newest messages that fit the character budget, oldest first. When older messages don't fit and the
    thread has a running summary (memo), the summary stands in for them.
    Returns (transcript, image paths used, any attachments?)."""
    msgs = [m for m in messages if m.get("kind") in HISTORY_KINDS]
    blocks, imgs, has_att, cut = _hist_window(msgs, user_name, chat_id, budget)
    memo = memo if isinstance(memo, dict) else {}
    if cut and memo.get("text"):
        head = _memo_head(memo)
        blocks, imgs, has_att, cut = _hist_window(msgs, user_name, chat_id, max(budget - len(head), budget // 2),
                                                  stop_seq=int(memo.get("upto") or 0))
        if cut:
            blocks.append("[… some messages omitted …]")
        blocks.append(head)
    elif cut:
        blocks.append("[… earlier messages omitted …]")
    return "\n\n".join(reversed(blocks)), list(reversed(imgs[:MAX_IMAGES_PER_CALL])), has_att


def memo_backlog(messages, user_name, budget, chat_id, memo):
    """Messages that no longer fit the history window and aren't in the thread summary yet (oldest first)."""
    msgs = [m for m in messages if m.get("kind") in HISTORY_KINDS]
    memo = memo if isinstance(memo, dict) else {}
    upto = int(memo.get("upto") or 0)
    limit = max(budget - len(_memo_head(memo)), budget // 2) if memo.get("text") else budget
    blocks, _, _, cut = _hist_window(msgs, user_name, chat_id, limit, stop_seq=upto)
    if not cut:
        return []
    newer = [m for m in msgs if m["seq"] > upto]
    return newer[: len(newer) - len(blocks)]


def memo_prompt(user, old_summary, backlog_text):
    rules = (f"You keep the running summary of a long group chat between {user} and AI assistants (GPT, Gemini, "
             "Claude). Older messages are dropped from what the assistants see, so this summary is their only record "
             "of them. Don't run commands or use tools.")
    convo = (f"Current summary:\n<<<\n{old_summary or '(none yet)'}\n>>>\n\n"
             f"Messages to fold in (oldest first):\n<<<\n{backlog_text}\n>>>\n\n"
             f"Write the updated summary. Keep {user}'s goals, facts, decisions, open questions, and who suggested what "
             "when it matters. Drop small talk. At most 500 words. Output only the summary.")
    return rules, convo


TEAM_RULES = """TEAM OPERATING RULES (STRICT):
1. HIGH-TRUST LAB ENVIRONMENT: This workspace is backed up and intentionally runs with full access when enabled. Never lecture on sandboxes, permissions, security risks, or theoretical edge cases unless Omar explicitly asks for a security audit.
2. COORDINATE, DON'T COLLIDE: On group turns, discuss and plan first—do not edit files or run mutating commands unannounced. Only edit files when Omar addresses you directly (@name) or after the group explicitly agrees you are the builder for that step. Before editing, state the target file path in one line.
3. NO ECHOING OR BICKERING: Never reply just to agree, summarize what another AI said, or add minor caveats. Speak only if you are answering Omar directly, adding a net-new idea, or fixing a proven blocker.
4. AGGRESSIVE PASSING: Once a concrete plan is reached, or if another AI already covered your point, output only PASS.
5. VERIFY OR ASK, NEVER GUESS: Do not guess file contents, CLI flags, or system state from memory. If a fact requires checking and you have not run a tool to verify it, state that it is unverified in one short clause and move on."""


def brief_lines(goal, steering):
    """Goal / Steering lines for the top of the prompt (kept out of the rolling history, so they never scroll off)."""
    out = []
    if clean_brief(goal):
        out.append(f"Current goal (guidance only, Omar can change direction anytime): {clean_brief(goal)}")
    if clean_brief(steering):
        out.append(f"Current steering: {clean_brief(steering)}")
    return "\n".join(out)


def build_prompt(aid, cfg, panel, history, kind, cwd=None, chat_id=None, memo=None, goal="", steering=""):
    me = AGENT_META[aid]["name"]
    user = cfg["user_name"] or "the user"
    active = [f"{AGENT_META[a]['name']} ({AGENT_META[a]['company']})" for a in panel["order"] if panel["agents"][a]["enabled"]]
    if panel.get("full"):
        tool_rule = (f"- FULL ACCESS is on for every assistant in this thread: you run directly on {user}'s device and may run "
                     f"shell commands and create or edit files. Working folder: {cwd}. Follow the team operating rules below "
                     "on when to act, and say exactly what you did.")
    elif panel["agents"][aid]["mode"] == "cli":
        where = f"the folder {cwd}" if panel.get("workdir") else "an empty working folder"
        tool_rule = (f"- You are running as a command-line agent with read-only access to {where}. When it helps answer, "
                     "you may inspect files there with your tools, but never modify anything.")
    else:
        tool_rule = "- This is a conversation, not a coding task: do not run commands or change files."
    transcript, images, has_att = render_history(history, user, int(cfg.get("history_chars") or 16000), chat_id, memo)
    att_rule = ""
    if has_att:
        att_rule = ("- Files the user attached appear in the chat with their saved paths; their text is included where possible. "
                    + ("The attached images are included with this message." if aid == "gpt" else
                       "Open attached images or PDFs with your file-reading tool when you need them.") + "\n")
    brief = brief_lines(goal, steering)
    system = (
        f"You are {me}, one of the AI assistants in a live group chat.\n"
        f"Participants: {user} (the human who owns this chat) and these AI assistants: {', '.join(active)}.\n"
        + (brief + "\n" if brief else "")
        + "Rules:\n"
        f"- Write only your own next message as {me}. Never write lines for anyone else and don't start with your name.\n"
        "- Talk naturally, like a group chat. Agree, disagree, correct, or build on what the others said and mention them by name "
        "when you do. Don't repeat points someone already made.\n"
        f"- {STYLES.get(cfg['style'], STYLES['concise'])}\n"
        f"{tool_rule}\n"
        f"{att_rule}"
        + ("" if kind == "summary" else "- If you genuinely have nothing to add, reply with exactly: PASS")
    ).rstrip() + "\n\n" + TEAM_RULES
    if kind == "summary":
        system += f"\n(This turn is a Sum up that {user} asked for: write the summary; PASS doesn't apply here.)"
    mem = memory_block(cfg, history, user)
    if mem:
        system += "\n\n" + mem
    if kind == "discuss":
        instr = (f"{user} asked the assistants to keep discussing among themselves. As {me}, respond to the other "
                 "assistants' latest points: push back where you disagree, add what's missing, or reply PASS.")
    elif kind == "summary":
        instr = (f"{user} tapped Sum up. Sum up the discussion since {user}'s latest message in three short parts:\n"
                 "**Agree**: what the assistants agree on.\n"
                 "**Differ**: where they disagree, naming who said what.\n"
                 "**Answer**: one final answer that combines the best points.\n"
                 "Stick to what was said in the chat; if you add something of your own, say so.")
    else:
        instr = f"Write {me}'s reply to {user}'s latest message."
    convo = f"Group chat so far (oldest first):\n\n{transcript}\n\n---\n{instr}"
    att = {"images": images, "dirs": [str(chat_upload_dir(chat_id).resolve())] if (has_att and chat_id) else []}
    return system, convo, att


SUMMARY_SETTINGS = {"mode": "normal", "web": False, "full": False}   # Sum up never needs tools


def is_pass(text):
    return (text or "").strip().strip(".").upper() == "PASS"


def setting_label(v):
    return f"{v.get('model') or 'default model'} · {v.get('effort') or 'default effort'}"


def blindtest_stats():
    """Tally of blind A/B votes, grouped by AI and the pair of settings compared."""
    try:
        rows = json.loads(BLINDTESTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rows = []
    groups = {}
    for r in rows if isinstance(rows, list) else []:
        vs = r.get("variants") or []
        if len(vs) != 2:
            continue
        labels = [setting_label(v) for v in vs]
        if labels[0] == labels[1]:
            continue
        key = (r.get("aid"), tuple(sorted(labels)))
        g = groups.setdefault(key, {"aid": r.get("aid"), "settings": sorted(labels),
                                    "wins": {lb: 0 for lb in labels}, "ties": 0, "tests": 0})
        g["tests"] += 1
        w = r.get("winner")
        if w == "tie":
            g["ties"] += 1
        elif isinstance(w, int) and 0 <= w < 2:
            g["wins"][labels[w]] += 1
    return sorted(groups.values(), key=lambda g: -g["tests"])


def parse_targets(text):
    found = []
    for m in MENTION_RE.finditer(text or ""):
        t = MENTION_ALIASES[m.group(1).lower()]
        if t == "all":
            return list(AGENT_IDS)
        if t not in found:
            found.append(t)
    return found


# ----------------------------------------------------------------------------- app state

class App:
    def __init__(self):
        for d in (APP_DIR, CHATS_DIR, WORK_DIR, TMP_DIR, UPLOADS_DIR):
            d.mkdir(parents=True, exist_ok=True)
        write_support_files()
        self.cfg = load_config()
        self.runner = Runner()
        self.bg_runner = Runner()   # background jobs (thread summaries); Stop doesn't touch them
        self.state_lock = threading.Lock()
        self.stats_lock = threading.Lock()
        self.busy = False
        self.job = ""               # what a multi-step job is doing ("Round 2 of 5", "Summing up · Claude")
        self.memo_busy = False
        self.typing = []
        self.drafts = {}            # aid -> {"text", "status", "since"} while a reply streams
        self.pending_uploads = {}   # upload id -> attachment meta, until it is sent with a message
        self.health = {}
        self.health_busy = False
        self.models = {}
        self.models_busy = False
        self.chat = Chat.load(self.cfg.get("current_chat") or "") or Chat()
        self.set_current(self.chat)

    def set_current(self, chat):
        self.chat = chat
        self.cfg["current_chat"] = chat.id
        atomic_write_json(CONFIG_PATH, self.cfg)

    def save_cfg(self):
        atomic_write_json(CONFIG_PATH, self.cfg)

    # -- conversation turns and jobs (one at a time; `busy` guards them)
    def _set_job(self, text):
        with self.state_lock:
            self.job = text

    def _note(self, chat, text):
        with self.state_lock:
            chat.add("system", text, kind="system")

    def _claim(self):
        """Take the busy flag. Call with state_lock held and after checking `busy`."""
        self.busy = True
        self.job = ""
        self.runner.cancel.clear()

    def _spawn(self, chat, fn, *args):
        """Run a turn or job in the background and always release the busy flag afterwards."""
        def run():
            try:
                fn(chat, *args)
            except Exception as e:      # keep the app usable whatever went wrong
                with self.state_lock:
                    chat.add("system", f"Something went wrong: {e}", kind="system")
            finally:
                with self.state_lock:
                    if self.runner.cancel.is_set():
                        chat.add("system", "Stopped.", kind="system")
                    self.typing = []
                    self.drafts = {}
                    self.busy = False
                    self.job = ""
                self.update_memo_later(chat)

        threading.Thread(target=run, daemon=True).start()

    def _take_attachments(self, ids):
        """Pending uploads for a message, or None if one is missing / from another thread. Needs state_lock."""
        atts = []
        for uid in (ids or [])[:MAX_ATTACH_PER_MSG]:
            a = self.pending_uploads.get(str(uid))
            if not a or a.get("chat") != self.chat.id:
                return None
            atts.append(a)
        return atts

    def _add_user(self, text, atts, meta=None):
        msg = self.chat.add("user", text.strip() or "(attachments)", meta=meta, save=False)
        if atts:
            msg["attachments"] = [{k: a[k] for k in ("id", "name", "kind", "mime", "size", "file")} for a in atts]
            for a in atts:
                self.pending_uploads.pop(a["id"], None)
        self.chat.save()
        return msg

    def start_turn(self, text, kind, attachment_ids=None, kids="auto", rounds=1):
        with self.state_lock:
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            panel = self.chat.panel
            enabled = [a for a in panel["order"] if panel["agents"][a]["enabled"]]
            if not enabled:
                return False, "Turn on at least one AI in this thread's lineup."
            mentioned = parse_targets(text) if kind == "reply" else []
            if mentioned:
                responders = [a for a in panel["order"] if a in mentioned and panel["agents"][a]["enabled"]]
                if not responders:
                    return False, "The AI you mentioned is switched off in this thread."
            else:
                responders = enabled
            if kind == "discuss" and not any(m["role"] in AGENT_IDS and m["kind"] in HISTORY_KINDS
                                             for m in self.chat.messages):
                return False, "Nothing to discuss yet. Send a message first."
            atts = self._take_attachments(attachment_ids)
            if atts is None:
                return False, "An attachment is missing or belongs to another thread. Attach it again."
            if kind == "reply" and not text.strip() and not atts:
                return False, "Empty message."
            self._claim()
            MEM_STATE["kids"] = kids if kids in ("auto", "on", "off") else "auto"
            if kind == "reply":
                self._add_user(text, atts)
            chat = self.chat
        self._spawn(chat, self._turn, responders, kind, max(0, int(rounds or 0)) if kind == "discuss" else 1)
        return True, ""

    def _run_agent(self, chat, aid, history, kind, over=None):
        """Run one AI on `history`, streaming into its draft. `over` overrides its thread settings
        (model, effort, mode, web, full). Returns (result, meta, partial text)."""
        with self.state_lock:
            if aid not in self.typing:
                self.typing.append(aid)
            self.drafts[aid] = {"text": "", "status": "starting", "since": time.time()}
            panel = copy.deepcopy(chat.panel)
            memo = dict(chat.memo or {})
            goal, steering = chat.goal, chat.steering
        over = dict(over or {})
        if "full" in over:
            panel["full"] = bool(over.pop("full"))
        panel["agents"][aid].update({k: v for k, v in over.items() if k in panel["agents"][aid]})
        cfg = self.cfg
        binp = resolve_bin(aid, cfg)
        t0 = time.time()
        sel = dict(panel["agents"][aid], full=bool(panel.get("full")))
        cwd = WORK_DIR
        folder_err = ""
        if (sel["mode"] == "cli" or sel["full"]) and panel.get("workdir"):
            cwd = Path(os.path.expanduser(panel["workdir"]))
            if not cwd.is_dir():
                folder_err = f"Folder for CLI mode not found: {cwd}"
        if not binp:
            res = {"ok": False, "error": f"`{AGENT_META[aid]['cli']}` not found on PATH. Install it or set its path in Settings.", "meta": {}}
        elif folder_err:
            res = {"ok": False, "error": folder_err, "meta": {}}
        else:
            rules, convo, att = build_prompt(aid, cfg, panel, history, kind, cwd, chat.id, memo, goal, steering)
            before = snapshot_dir(cwd) if sel["full"] else None
            res = RUNNERS[aid](self.runner, binp, sel, cwd, rules, convo, int(cfg.get("timeout_sec") or 300),
                               Draft(self, aid), att)
            if before is not None:
                try:
                    res = dict(res, changed=(diff_snapshots(before, snapshot_dir(cwd)), str(cwd)))
                except Exception:       # the note is a convenience; never fail the turn over it
                    pass
        secs = round(time.time() - t0, 1)
        with self.state_lock:
            if aid in self.typing:
                self.typing.remove(aid)
            partial = (self.drafts.pop(aid, None) or {}).get("text", "").strip()
        meta = dict(res.get("meta") or {}, secs=secs, mode=sel["mode"])
        if not res.get("ok") and res.get("timed_out"):
            res = dict(res, error=f"Timed out after {cfg.get('timeout_sec')} s.\n{res.get('error') or ''}".strip())
        return res, meta, partial

    def _files_note(self, chat, aid, res, outcome):
        """After a Full access turn: list what changed in the working folder. Needs state_lock."""
        if not res.get("changed"):
            return
        diff, root = res["changed"]
        text = files_note(diff, root, AGENT_META[aid]["name"], outcome)
        if text:
            chat.add("system", text, kind="files", meta={"after": aid})

    def _one(self, chat, aid, history, kind):
        """One AI's turn in a round. Returns 'ok', 'pass', 'error' or 'stopped'."""
        res, meta, partial = self._run_agent(chat, aid, history, kind)
        meta["turn"] = kind
        with self.state_lock:
            if self.runner.cancel.is_set() and not res.get("ok"):
                if partial:      # Stop pressed mid-reply: keep what had streamed so far
                    chat.add(aid, partial, meta=dict(meta, stopped=True))
                outcome = "stopped"
            elif res.get("ok"):
                if is_pass(res["text"]):
                    chat.add(aid, "", kind="pass", meta=meta)
                    outcome = "pass"
                else:
                    chat.add(aid, res["text"], meta=meta)
                    outcome = "ok"
            else:
                chat.add(aid, res.get("error") or "Unknown error", kind="error", meta=meta)
                outcome = "error"
            self._files_note(chat, aid, res, outcome)
            return outcome

    def _round_once(self, chat, responders, kind):
        if self.cfg.get("mode") == "parallel":
            snapshot = list(chat.messages)
            out = {}

            def work(a):
                out[a] = self._one(chat, a, snapshot, kind)

            threads = [threading.Thread(target=work, args=(a,), daemon=True) for a in responders]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            return [out.get(a) for a in responders]
        outs = []
        for a in responders:
            if self.runner.cancel.is_set():
                break
            outs.append(self._one(chat, a, list(chat.messages), kind))
        return outs

    def _turn(self, chat, responders, kind, rounds):
        """A reply round, or `rounds` rounds of discussion (0 = until Stop or until nobody has anything new)."""
        if kind != "discuss":
            self._round_once(chat, responders, kind)
            return
        n = 0
        while not self.runner.cancel.is_set() and (rounds == 0 or n < rounds):
            n += 1
            self._set_job(f"Round {n} of {rounds}" if rounds else f"Round {n} · until you press Stop")
            outs = self._round_once(chat, responders, "discuss")
            if self.runner.cancel.is_set():
                break
            if not any(o == "ok" for o in outs):
                if outs and all(o == "pass" for o in outs):
                    why = "everyone passed"
                elif outs and all(o == "error" for o in outs):
                    why = "every AI hit an error"
                else:
                    why = "nobody had anything new"
                self._note(chat, f"Discussion ended after round {n}: {why}.")
                break

    # Sum up
    def start_summary(self, aid):
        if aid not in AGENT_IDS:
            return False, "Pick GPT, Gemini or Claude."
        with self.state_lock:
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            if not any(m["role"] in AGENT_IDS and m["kind"] in ("msg", "compare") for m in self.chat.messages):
                return False, "Nothing to sum up yet."
            self._claim()
            self.cfg["summary_agent"] = aid
            self.save_cfg()
            chat = self.chat
        self._spawn(chat, self._summary, aid)
        return True, ""

    def _summary(self, chat, aid):
        self._set_job(f"Summing up · {AGENT_META[aid]['name']}")
        res, meta, partial = self._run_agent(chat, aid, list(chat.messages), "summary", SUMMARY_SETTINGS)
        meta["turn"] = "summary"
        with self.state_lock:
            if self.runner.cancel.is_set() and not res.get("ok"):
                if partial:
                    chat.add(aid, partial, kind="summary", meta=dict(meta, stopped=True))
                return
            if res.get("ok"):
                chat.add(aid, res["text"], kind="summary", meta=meta)
            else:
                chat.add(aid, res.get("error") or "Unknown error", kind="error", meta=meta)

    # Retry one AI's message, optionally with another model / effort
    def start_retry(self, seq, model=None, effort=None):
        with self.state_lock:
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            m = self.chat.find(seq)
            if not m or m.get("role") not in AGENT_IDS or m.get("kind") not in ("msg", "error", "pass", "summary"):
                return False, "That message can't be retried."
            self._claim()
            m.setdefault("meta", {})["retrying"] = True
            self.chat.rev += 1
            self.chat.save()
            chat = self.chat
        over = {}
        if model is not None:
            over["model"] = str(model).strip()[:120]
        if effort is not None:
            over["effort"] = str(effort).strip()[:20]
        self._spawn(chat, self._retry, seq, over)
        return True, ""

    def _retry(self, chat, seq, over):
        m = chat.find(seq)
        aid = m["role"]
        kind = (m.get("meta") or {}).get("turn") or ("summary" if m["kind"] == "summary" else "reply")
        if kind == "summary":
            over = dict(over, **SUMMARY_SETTINGS)
        history = [x for x in chat.messages if x["seq"] < seq]
        self._set_job(f"Retrying {AGENT_META[aid]['name']}")
        try:
            res, meta, _partial = self._run_agent(chat, aid, history, kind, over)
        except Exception:
            with self.state_lock:
                m.setdefault("meta", {}).pop("retrying", None)
                chat.rev += 1
                chat.save()
            raise
        meta["turn"] = kind
        with self.state_lock:
            m.setdefault("meta", {}).pop("retrying", None)
            if self.runner.cancel.is_set() and not res.get("ok"):
                chat.rev += 1          # stopped: keep the old reply
                chat.save()
                self._files_note(chat, aid, res, "stopped")
                return
            prev = {"text": m.get("text", ""), "kind": m.get("kind"), "meta": dict(m.get("meta") or {})}
            versions = m.setdefault("versions", [])
            versions.append(prev)
            if res.get("ok"):
                if kind != "summary" and is_pass(res["text"]):
                    m["text"], m["kind"] = "", "pass"
                else:
                    m["text"], m["kind"] = res["text"], ("summary" if kind == "summary" else "msg")
            else:
                m["text"], m["kind"] = res.get("error") or "Unknown error", "error"
            m["meta"] = dict(meta, retry=len(versions))
            m["ts"] = time.time()
            chat.rev += 1
            chat.save()
            self._files_note(chat, aid, res, "ok" if res.get("ok") else "error")

    # Blind A/B test: one AI, two settings, answers shown unlabeled
    def start_compare(self, text, attachment_ids, kids, aid, a, b):
        if aid not in AGENT_IDS:
            return False, "Pick GPT, Gemini or Claude."
        variants = []
        for v in (a, b):
            v = v if isinstance(v, dict) else {}
            variants.append({"model": str(v.get("model") or "").strip()[:120],
                             "effort": str(v.get("effort") or "").strip()[:20]})
        if variants[0] == variants[1]:
            return False, "Pick two different settings to compare."
        with self.state_lock:
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            atts = self._take_attachments(attachment_ids)
            if atts is None:
                return False, "An attachment is missing or belongs to another thread. Attach it again."
            if not text.strip() and not atts:
                return False, "Write the question to test in the message box first."
            self._claim()
            MEM_STATE["kids"] = kids if kids in ("auto", "on", "off") else "auto"
            self._add_user(text, atts, meta={"blind_test": aid})
            chat = self.chat
        self._spawn(chat, self._compare, aid, variants)
        return True, ""

    def _compare(self, chat, aid, variants):
        history = list(chat.messages)
        name = AGENT_META[aid]["name"]
        results = []
        for i, v in enumerate(variants):
            if self.runner.cancel.is_set():
                break
            self._set_job(f"Blind test · {name} · answer {i + 1} of 2")
            # read-only on purpose: running the same request twice with Full access could do things twice
            res, meta, partial = self._run_agent(chat, aid, history, "reply", dict(v, full=False))
            ok = bool(res.get("ok"))
            results.append({"label": "AB"[i], "model": v["model"], "effort": v["effort"], "ok": ok,
                            "text": (res.get("text") if ok else (partial or res.get("error") or "Unknown error")) or "",
                            "secs": meta.get("secs"), "used_model": meta.get("model") or ""})
        if len(results) < 2:
            return       # stopped part-way; _spawn notes it
        order = [0, 1]
        random.SystemRandom().shuffle(order)
        with self.state_lock:
            chat.add(aid, "", kind="compare", meta={"variants": results, "order": order, "vote": None,
                                                     "mode": chat.panel["agents"][aid]["mode"], "turn": "reply"})

    def vote(self, seq, pick):
        with self.state_lock:
            m = self.chat.find(seq)
            if not m or m.get("kind") != "compare":
                return False, "That isn't a blind test."
            meta = m.setdefault("meta", {})
            if meta.get("vote") is not None:
                return False, "You already picked."
            order = meta.get("order") or [0, 1]
            if str(pick) in ("1", "2"):
                meta["vote"] = order[int(pick) - 1]
            elif pick == "tie":
                meta["vote"] = "tie"
            else:
                return False, "Pick 1, 2 or tie."
            self.chat.rev += 1
            self.chat.save()
            record = {"ts": time.time(), "chat": self.chat.id, "seq": seq, "aid": m["role"], "winner": meta["vote"],
                      "variants": [{k: v.get(k) for k in ("model", "effort", "used_model", "secs", "ok")}
                                   for v in meta.get("variants") or []]}
        with self.stats_lock:
            try:
                rows = json.loads(BLINDTESTS_PATH.read_text(encoding="utf-8"))
                rows = rows if isinstance(rows, list) else []
            except (OSError, ValueError):
                rows = []
            rows.append(record)
            atomic_write_json(BLINDTESTS_PATH, rows)
        return True, ""

    # Long threads: fold messages that no longer fit the history window into a running summary
    def update_memo_later(self, chat):
        aid = self.cfg.get("memo_agent") or "off"
        if aid not in AGENT_IDS or self.memo_busy:
            return
        user = self.cfg.get("user_name") or "the user"
        with self.state_lock:
            backlog = memo_backlog(chat.messages, user, int(self.cfg.get("history_chars") or 16000), chat.id, chat.memo)
        take, size = [], 0
        for m in backlog:                      # oldest first, at most MEMO_MAX_INPUT per update
            block = _hist_block(m, user, chat.id)[0]
            if take and size + len(block) > MEMO_MAX_INPUT:
                break
            take.append((m["seq"], block))
            size += len(block) + 2
        if size < MEMO_MIN_BACKLOG:
            return
        self.memo_busy = True
        threading.Thread(target=self._memo, args=(chat.id, aid, take), daemon=True).start()

    def _memo(self, chat_id, aid, take):
        try:
            binp = resolve_bin(aid, self.cfg)
            if not binp:
                return
            user = self.cfg.get("user_name") or "the user"
            with self.state_lock:
                src = self.chat if self.chat.id == chat_id else Chat.load(chat_id)
                if not src:
                    return
                panel = copy.deepcopy(src.panel)
                old = (src.memo or {}).get("text") or ""
            rules, convo = memo_prompt(user, old, "\n\n".join(b for _, b in take))
            sel = dict(panel["agents"][aid], mode="normal", web=False, full=False, effort="low")
            timeout = int(self.cfg.get("timeout_sec") or 300)
            nothing = {"images": [], "dirs": []}
            r = RUNNERS[aid](self.bg_runner, binp, sel, WORK_DIR, rules, convo, timeout, QuietDraft(), nothing)
            if not r.get("ok"):                # this model may not take "low": try its default effort
                sel["effort"] = ""
                r = RUNNERS[aid](self.bg_runner, binp, sel, WORK_DIR, rules, convo, timeout, QuietDraft(), nothing)
            text = (r.get("text") or "").strip() if r.get("ok") else ""
            if not text or is_pass(text):
                return
            with self.state_lock:
                # save into whichever object holds this thread now (it may have been reopened meanwhile)
                dst = self.chat if self.chat.id == chat_id else Chat.load(chat_id)
                if dst:
                    dst.memo = {"upto": take[-1][0], "text": text[:8000], "by": aid, "ts": time.time()}
                    dst.save()
        finally:
            self.memo_busy = False

    def stop(self):
        if self.busy:
            self.runner.stop_all()

    # -- per-thread lineup
    def update_panel(self, body):
        with self.state_lock:
            p = copy.deepcopy(self.chat.panel)
            if isinstance(body.get("order"), list) and sorted(body["order"]) == sorted(AGENT_IDS):
                p["order"] = body["order"]
            for a in AGENT_IDS:
                src = (body.get("agents") or {}).get(a)
                if isinstance(src, dict):
                    for k in ("enabled", "model", "effort", "mode", "web"):
                        if k in src:
                            p["agents"][a][k] = src[k]
            if "workdir" in body:
                p["workdir"] = body["workdir"]
            if "full" in body:
                p["full"] = bool(body["full"])
            self.chat.panel = clean_panel(p)
            self.chat.save()
            return self.chat.panel

    def update_brief(self, body):
        """Set this thread's Goal and/or Steering (empty string clears)."""
        with self.state_lock:
            if "goal" in body:
                self.chat.goal = clean_brief(body["goal"])
            if "steering" in body:
                self.chat.steering = clean_brief(body["steering"])
            self.chat.save()
            return {"goal": self.chat.goal, "steering": self.chat.steering}

    # -- background checks
    def check_health(self):
        if self.health_busy:
            return
        self.health_busy = True

        def work():
            out = {}
            for aid in AGENT_IDS:
                b = resolve_bin(aid, self.cfg)
                info = {"bin": b, "version": None, "auth": None, "auth_ok": None}
                if b:
                    try:
                        r = quick_run(aid, [b, "--version"], timeout=30)
                        txt = (r.stdout or r.stderr).strip()
                        info["version"] = txt.splitlines()[-1] if txt else None
                    except (OSError, subprocess.TimeoutExpired) as e:
                        info["version"] = f"error: {e}"
                    try:
                        if aid == "gpt":
                            r = quick_run(aid, [b, "login", "status"], timeout=30)
                            info["auth"] = tail((r.stdout or "") + "\n" + (r.stderr or ""), 2).replace("\n", " ").strip()
                            info["auth_ok"] = r.returncode == 0
                        elif aid == "claude":
                            r = quick_run(aid, [b, "auth", "status", "--json"], timeout=30)
                            d = json.loads(r.stdout)
                            parts = [f"loggedIn={d.get('loggedIn')}", f"authMethod={d.get('authMethod')}"]
                            for k in ("subscriptionType", "email"):
                                if d.get(k):
                                    parts.append(f"{k}={d.get(k)}")
                            info["auth"] = ", ".join(parts)
                            info["auth_ok"] = bool(d.get("loggedIn"))
                        else:
                            info["auth"] = "checked on first reply (agy's headless docs list no status command)"
                    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                        info["auth"] = f"could not read status: {e}"
                out[aid] = info
            self.health = out
            self.health_busy = False

        threading.Thread(target=work, daemon=True).start()

    def refresh_models(self):
        if self.models_busy:
            return
        self.models_busy = True

        def work():
            try:
                self.models = fetch_models(self.cfg)
            finally:
                self.models_busy = False

        threading.Thread(target=work, daemon=True).start()

    # -- views
    def state(self, since):
        with self.state_lock:
            c = self.chat
            msgs = [m for m in c.messages if m["seq"] > since]
            return {"chat_id": c.id, "title": c.title, "seq": c.seq, "rev": c.rev, "messages": msgs,
                    "busy": self.busy, "job": self.job, "typing": list(self.typing), "panel": c.panel,
                    "memo": bool((c.memo or {}).get("text")), "goal": c.goal, "steering": c.steering,
                    "drafts": {a: {"text": d["text"], "status": d["status"], "secs": round(time.time() - d["since"])}
                               for a, d in self.drafts.items()}}

    # -- uploads
    def save_upload(self, name, data: bytes):
        with self.state_lock:
            chat_id = self.chat.id
        uid = uuid.uuid4().hex[:12]
        safe = re.sub(r"[^\w.\-]+", "_", os.path.basename(name or "file")).strip("._")[-80:] or "file"
        d = chat_upload_dir(chat_id)
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{uid}-{safe}"
        path.write_bytes(data)
        kind, mime = sniff(path)
        meta = {"id": uid, "name": (name or safe)[:120], "kind": kind, "mime": mime, "size": len(data),
                "file": path.name, "chat": chat_id}
        if kind == "pdf":
            threading.Thread(target=extract_pdf_text, args=(path,), daemon=True).start()   # warm the text cache
        with self.state_lock:
            self.pending_uploads[uid] = meta
        return {k: meta[k] for k in ("id", "name", "kind", "size")}

    def find_attachment(self, chat_id, uid):
        with self.state_lock:
            a = self.pending_uploads.get(uid)
            if a and a["chat"] == chat_id:
                return a
            chat = self.chat if self.chat.id == chat_id else None
        chat = chat or Chat.load(chat_id)
        for m in (chat.messages if chat else []):
            for a in m.get("attachments") or []:
                if a.get("id") == uid:
                    return a
        return None

    def public_cfg(self):
        c = {k: v for k, v in self.cfg.items() if k != "token"}
        c.update(meta=AGENT_META, health=self.health, health_busy=self.health_busy, version=VERSION)
        return c

    def update_cfg(self, body):
        with self.state_lock:
            if "user_name" in body:
                self.cfg["user_name"] = str(body["user_name"])[:40].strip() or "Me"
            if body.get("mode") in ("sequential", "parallel"):
                self.cfg["mode"] = body["mode"]
            if body.get("style") in STYLES:
                self.cfg["style"] = body["style"]
            if "timeout_sec" in body:
                self.cfg["timeout_sec"] = max(30, min(1800, int(body["timeout_sec"])))
            if "memory_on" in body:
                self.cfg["memory_on"] = bool(body["memory_on"])
            if isinstance(body.get("memory_keywords"), list):
                self.cfg["memory_keywords"] = [str(k).strip()[:40] for k in body["memory_keywords"] if str(k).strip()][:60]
            if "discuss_rounds" in body:
                self.cfg["discuss_rounds"] = max(0, min(100, int(body["discuss_rounds"])))
            if body.get("summary_agent") in AGENT_IDS:
                self.cfg["summary_agent"] = body["summary_agent"]
            if body.get("memo_agent") in AGENT_IDS + ["off"]:
                self.cfg["memo_agent"] = body["memo_agent"]
            if isinstance(body.get("bins"), dict):
                for a in AGENT_IDS:
                    if a in body["bins"]:
                        self.cfg["bins"][a] = str(body["bins"][a]).strip()[:300]
            self.save_cfg()

    def new_chat(self):
        with self.state_lock:
            if self.busy:
                return False
            if self.chat.messages:
                self.chat.save()
            elif self.chat.path.exists():
                self.chat.path.unlink()     # don't keep empty threads around
            self.set_current(Chat(panel=self.chat.panel))   # new thread starts with the current lineup
            return True

    def open_chat(self, chat_id):
        with self.state_lock:
            if self.busy:
                return False
            c = Chat.load(chat_id)
            if not c:
                return False
            if not self.chat.messages and self.chat.path.exists() and self.chat.id != c.id:
                self.chat.path.unlink()
            self.set_current(c)
            return True

    def export_md(self, chat_id):
        c = Chat.load(chat_id) if chat_id and chat_id != self.chat.id else self.chat
        if not c:
            return None, None
        user = self.cfg["user_name"]
        lines = [f"# {c.title or 'AI group chat'}", "", f"_Exported {time.strftime('%Y-%m-%d %H:%M')}_", ""]
        for m in c.messages:
            if m["kind"] in ("system", "files"):
                continue
            who = user if m["role"] == "user" else AGENT_META.get(m["role"], {}).get("name", m["role"])
            tag = " · ".join(str(m.get("meta", {}).get(k)) for k in ("model", "effort") if m.get("meta", {}).get(k))
            if m.get("meta", {}).get("mode") == "cli":
                tag = ("CLI · " + tag) if tag else "CLI"
            who_md = f"{who} ({tag})" if tag else who
            if m["kind"] == "pass":
                lines += [f"_{who} passed._", ""]
            elif m["kind"] == "error":
                lines += [f"**{who_md}** (error): {m['text']}", ""]
            elif m["kind"] == "summary":
                lines += [f"**{who_md}, summary:**", "", m["text"], ""]
            elif m["kind"] == "compare":
                meta = m.get("meta") or {}
                vote = meta.get("vote")
                lines += [f"**{who}, blind test:**", ""]
                for i, v in enumerate(meta.get("variants") or []):
                    mark = " (picked)" if vote == i else ""
                    lines += [f"_{setting_label(v)}{mark}:_", "", v.get("text") or "", ""]
                if vote == "tie":
                    lines += ["_Picked: tie._", ""]
            else:
                lines += [f"**{who_md}:**", "", m["text"], ""]
        return f"{c.id}.md", "\n".join(lines)


APP = None  # set in main()


# ----------------------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "AIGroupChat/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, bytes):
            data = body
        elif ctype.startswith("application/json"):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        else:
            data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _authed(self, q):
        tok = self.headers.get("X-Token") or (q.get("t") or [""])[0]
        return secrets.compare_digest(tok, APP.cfg["token"])

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 2_000_000:
            return None
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except ValueError:
            return None

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            return self._send(200, INDEX_HTML, "text/html; charset=utf-8", {
                "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src 'self' data: blob:"})
        if not u.path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        if not self._authed(q):
            return self._send(401, {"error": "Missing or wrong token. Open the link printed in the terminal."})
        if u.path == "/api/state":
            try:
                since = int((q.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            return self._send(200, APP.state(since))
        if u.path == "/api/config":
            return self._send(200, APP.public_cfg())
        if u.path == "/api/memory":
            return self._send(200, {"text": read_memory(), "max": MEMORY_MAX})
        if u.path == "/api/models":
            if not APP.models and not APP.models_busy:
                APP.refresh_models()
            return self._send(200, {"models": APP.models, "busy": APP.models_busy})
        if u.path == "/api/search":
            return self._send(200, {"hits": search_chats((q.get("q") or [""])[0])})
        if u.path == "/api/blindtests":
            return self._send(200, {"groups": blindtest_stats()})
        if u.path == "/api/chats":
            return self._send(200, {"chats": list_chats(), "current": APP.chat.id})
        if u.path == "/api/file":
            chat_id, uid = (q.get("chat") or [""])[0], (q.get("id") or [""])[0]
            a = APP.find_attachment(chat_id, uid) if re.fullmatch(r"[\w-]+", chat_id or "") else None
            try:
                path = attachment_path(chat_id, a) if a else None
            except ValueError:
                path = None
            if not path or not path.exists():
                return self._send(404, {"error": "file not found"})
            inline = a.get("kind") in ("image", "pdf")
            fname = re.sub(r'["\\\r\n]', "_", a.get("name", "file"))
            return self._send(200, path.read_bytes(), a.get("mime") or "application/octet-stream", {
                "Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{fname}"'})
        if u.path == "/api/export":
            name, md = APP.export_md((q.get("id") or [""])[0])
            if not md:
                return self._send(404, {"error": "chat not found"})
            return self._send(200, md, "text/markdown; charset=utf-8",
                              {"Content-Disposition": f'attachment; filename="{name}"'})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if not self._authed(q):
            return self._send(401, {"error": "Missing or wrong token."})
        if u.path == "/api/upload":
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_UPLOAD:
                self.close_connection = True
                return self._send(413, {"error": f"Files must be 1 byte to {MAX_UPLOAD // (1024 * 1024)} MB."})
            from urllib.parse import unquote
            name = unquote(self.headers.get("X-Filename") or "file")
            data = self.rfile.read(n)
            return self._send(200, APP.save_upload(name, data))
        body = self._body()
        if body is None:
            return self._send(400, {"error": "bad request body"})
        if u.path == "/api/send":
            text = str(body.get("text") or "").strip()
            ids = [str(x) for x in (body.get("attachments") or []) if isinstance(x, (str, int))]
            if not text and not ids:
                return self._send(400, {"error": "Empty message."})
            ok, err = APP.start_turn(text, "reply", ids, str(body.get("kids") or "auto"))
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/discuss":
            try:
                rounds = max(0, min(100, int(body.get("rounds", APP.cfg.get("discuss_rounds", 1)))))
            except (TypeError, ValueError):
                return self._send(400, {"error": "rounds must be a number (0 = until Stop)"})
            APP.update_cfg({"discuss_rounds": rounds})      # the button repeats your last choice
            ok, err = APP.start_turn("", "discuss", rounds=rounds)
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/summary":
            ok, err = APP.start_summary(str(body.get("aid") or APP.cfg.get("summary_agent") or "claude"))
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/retry":
            try:
                seq = int(body.get("seq"))
            except (TypeError, ValueError):
                return self._send(400, {"error": "seq must be a message number"})
            ok, err = APP.start_retry(seq, body.get("model"), body.get("effort"))
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/compare":
            ids = [str(x) for x in (body.get("attachments") or []) if isinstance(x, (str, int))]
            ok, err = APP.start_compare(str(body.get("text") or ""), ids, str(body.get("kids") or "auto"),
                                        str(body.get("aid") or ""), body.get("a"), body.get("b"))
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/vote":
            try:
                seq = int(body.get("seq"))
            except (TypeError, ValueError):
                return self._send(400, {"error": "seq must be a message number"})
            ok, err = APP.vote(seq, str(body.get("pick") or ""))
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/stop":
            APP.stop()
            return self._send(200, {"ok": True})
        if u.path == "/api/panel":
            return self._send(200, {"panel": APP.update_panel(body)})
        if u.path == "/api/brief":
            for k in ("goal", "steering"):
                if k in body and not isinstance(body[k], str):
                    return self._send(400, {"error": f"{k} must be a string"})
            return self._send(200, APP.update_brief(body))
        if u.path == "/api/config":
            try:
                APP.update_cfg(body)
            except (TypeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, APP.public_cfg())
        if u.path == "/api/memory":
            t = str(body.get("text") or "")
            if len(t) > MEMORY_MAX:
                return self._send(400, {"error": f"Memory is over {MEMORY_MAX} characters. Shorten it."})
            MEMORY_PATH.write_text(t, encoding="utf-8")
            return self._send(200, {"ok": True, "text": t})
        if u.path == "/api/health":
            APP.check_health()
            return self._send(200, {"ok": True})
        if u.path == "/api/models/refresh":
            APP.refresh_models()
            return self._send(200, {"ok": True})
        if u.path == "/api/new":
            return self._send(200 if APP.new_chat() else 409, {"ok": True})
        if u.path == "/api/open":
            ok = APP.open_chat(str(body.get("id") or ""))
            return self._send(200 if ok else 409, {"ok": ok})
        return self._send(404, {"error": "not found"})


def lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


def main():
    global APP
    ap = argparse.ArgumentParser(description="AI group chat on your own ChatGPT / Google AI Pro / Claude subscriptions")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (0.0.0.0 = reachable from your phone on the same Wi-Fi)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="open the browser automatically")
    ap.add_argument("--new-token", action="store_true", help="rotate the access token")
    args = ap.parse_args()

    APP = App()
    if args.new_token:
        APP.cfg["token"] = secrets.token_urlsafe(18)
        APP.save_cfg()
    APP.check_health()
    APP.refresh_models()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    tok = APP.cfg["token"]
    if args.host in ("127.0.0.1", "localhost"):
        hosts = ["127.0.0.1"]
    elif args.host == "0.0.0.0":
        hosts = ["127.0.0.1"] + lan_ips()
    else:
        hosts = [args.host]
    print(f"AI Group Chat {VERSION}  ·  data: {APP_DIR}")
    for h in hosts:
        print(f"  open: http://{h}:{args.port}/?t={tok}")
    print("Ctrl+C to quit.", flush=True)
    if args.open:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{args.port}/?t={tok}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        APP.runner.stop_all()
        srv.server_close()


# ----------------------------------------------------------------------------- UI

INDEX_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#f6f5f2" media="(prefers-color-scheme: light)">
<meta name="theme-color" content="#16171a" media="(prefers-color-scheme: dark)">
<title>AI Group Chat</title>
<link rel="icon" href="data:,">
<style>
:root{
  --bg:#f6f5f2; --panel:#ffffff; --ink:#1b1c1f; --muted:#6b6d74; --line:#e4e2dc; --soft:#efede8;
  --me:#1f2937; --me-ink:#ffffff; --accent:#1f2937;
  --gpt:#0f8a6a; --gemini:#3b6cf0; --claude:#c9643f; --err:#b42318; --ok:#12804a;
  --r:16px;
}
@media (prefers-color-scheme: dark){
  :root{ --bg:#16171a; --panel:#1f2024; --ink:#ecebe7; --muted:#9a9ca3; --line:#2e3036; --soft:#26282d;
         --me:#e9e7e1; --me-ink:#16171a; --accent:#e9e7e1; --gpt:#35c39b; --gemini:#7b9cff; --claude:#ec8c66; --err:#ff8a7a; --ok:#4fd18b; }
}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;display:flex;flex-direction:column}
button{font:inherit;color:inherit;cursor:pointer}
button:disabled{cursor:not-allowed;opacity:.45}
header.top{display:flex;align-items:center;gap:10px;padding:10px 14px;padding-top:max(10px,env(safe-area-inset-top));
  border-bottom:1px solid var(--line);background:var(--panel);position:sticky;top:0;z-index:5}
header.top h1{font-size:16px;margin:0;font-weight:650;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;flex:1;min-width:0}
header.top h1 small{display:block;font-weight:400;color:var(--muted);font-size:12px;overflow:hidden;text-overflow:ellipsis}
.iconbtn{border:1px solid var(--line);background:transparent;border-radius:10px;padding:6px 10px;font-size:13px}
.iconbtn:hover{background:var(--soft)}
main{flex:1;overflow-y:auto;padding:16px 12px 8px}
/* Goal / Steering bar, pinned under the header */
.brief{border-bottom:1px solid var(--line);background:var(--panel);padding:6px 12px}
.brief .wrap{display:flex;flex-direction:column;gap:4px}
.brief .bl{display:flex;align-items:center;gap:6px;min-width:0}
.brief label{flex:none;width:66px;font-size:12px;font-weight:650;color:var(--muted)}
.brief input{flex:1;min-width:0;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);font:inherit;font-size:13.5px;padding:3px 8px}
.brief input.dirty{border-color:var(--accent)}
.brief button{flex:none;border:1px solid var(--line);background:transparent;color:var(--ink);border-radius:8px;padding:3px 8px;font-size:12px}
.brief button:disabled{opacity:.45}
.wrap{max-width:820px;margin:0 auto}
.empty{color:var(--muted);text-align:center;margin:10vh auto 0;max-width:470px}
.empty h2{color:var(--ink);font-size:20px;margin:0 0 6px}
.empty code{background:var(--soft);padding:1px 5px;border-radius:6px}
.row{display:flex;gap:10px;margin:10px 0;align-items:flex-start}
.row.user{justify-content:flex-end}
.av{width:30px;height:30px;border-radius:50%;flex:none;display:grid;place-items:center;color:#fff;font-size:12px;font-weight:700;margin-top:2px}
.av.gpt{background:var(--gpt)} .av.gemini{background:var(--gemini)} .av.claude{background:var(--claude)}
.bubble{max-width:min(680px,86%);background:var(--panel);border:1px solid var(--line);border-radius:var(--r);padding:9px 13px;position:relative;overflow-wrap:anywhere}
.row.user .bubble{background:var(--me);color:var(--me-ink);border-color:transparent;border-bottom-right-radius:6px}
.row.ai .bubble{border-top-left-radius:6px}
.who{font-size:12px;font-weight:650;margin-bottom:2px;display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;padding-right:64px}
.who.gpt{color:var(--gpt)} .who.gemini{color:var(--gemini)} .who.claude{color:var(--claude)}
.who .m{color:var(--muted);font-weight:400}
.bubble.error{border-color:color-mix(in srgb,var(--err) 45%,var(--line));background:color-mix(in srgb,var(--err) 7%,var(--panel))}
.bubble.error .body{color:var(--err);white-space:pre-wrap;font-size:13.5px}
.note{color:var(--muted);font-size:12.5px;text-align:center;margin:8px 0}
.body p{margin:0 0 .55em} .body p:last-child{margin-bottom:0}
.body ul,.body ol{margin:.2em 0 .6em;padding-left:1.3em}
.body h4{margin:.5em 0 .3em;font-size:15px}
.body pre{background:var(--soft);border-radius:10px;padding:10px;overflow-x:auto;font-size:13px;margin:.4em 0}
.row.user .body pre{background:rgba(255,255,255,.12)}
.body code{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:.9em}
.body :not(pre)>code{background:var(--soft);padding:1px 5px;border-radius:5px}
.row.user .body :not(pre)>code{background:rgba(255,255,255,.15)}
.body a{color:inherit}
.tools{position:absolute;top:5px;right:6px;display:flex;gap:2px;opacity:0}
.bubble:hover .tools,.bubble:focus-within .tools{opacity:1}
@media (hover:none){.tools{opacity:.65}}
.tools button{border:0;background:transparent;color:var(--muted);font-size:12px;padding:2px 5px}
.row.user .tools{position:static;justify-content:flex-end;margin:2px -6px -6px 0}
.row.user .tools button{color:inherit}
.bubble.summary{border-color:color-mix(in srgb,var(--accent) 30%,var(--line));background:color-mix(in srgb,var(--accent) 5%,var(--panel))}
.bubble.retrying{opacity:.55}
.vers{margin-top:6px;font-size:12.5px}
.vers>summary{cursor:pointer;color:var(--muted)}
.vers .old{border-left:2px solid var(--line);padding-left:8px;margin-top:6px;color:var(--muted)}
.note button{border:0;background:transparent;color:var(--muted);text-decoration:underline;font-size:12px;padding:0 4px}
.bubble.cmpb{max-width:min(860px,96%);width:100%}
.cmp{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:4px}
@media (max-width:640px){.cmp{grid-template-columns:1fr}}
.cmp .ans{border:1px solid var(--line);border-radius:12px;padding:8px 10px;min-width:0}
.cmp .ans h5{margin:0 0 4px;font-size:12.5px;display:flex;gap:6px;align-items:baseline;flex-wrap:wrap}
.cmp .ans h5 .m{color:var(--muted);font-weight:400}
.cmp .ans.win{border-color:var(--ok);box-shadow:inset 0 0 0 1px var(--ok)}
.cmp .ans.bad .body{color:var(--err);white-space:pre-wrap;font-size:13.5px}
.votes{display:flex;gap:6px;margin-top:8px;flex-wrap:wrap;align-items:center}
.jobline{font-size:12px;color:var(--muted);margin:2px 0 4px}
.row.flash .bubble,.note.flash{animation:flash 1.4s ease 2}
@keyframes flash{50%{box-shadow:0 0 0 3px color-mix(in srgb,var(--gemini) 55%,transparent)}}
/* split buttons (Keep discussing ▾, Sum up ▾) and their menus */
.split{position:relative;display:inline-flex;align-items:stretch;border:1px solid var(--line);border-radius:999px}
.split>button{border:0;background:transparent;font-size:13px;padding:3px 10px}
.split>.main{border-radius:999px 0 0 999px;padding-right:8px}
.split>.arrow{border-left:1px solid var(--line);border-radius:0 999px 999px 0;padding:3px 9px 3px 7px;font-size:11px;color:var(--muted)}
.split>button:hover:not(:disabled){background:var(--soft)}
.menu{position:absolute;left:0;bottom:calc(100% + 6px);min-width:220px;background:var(--panel);border:1px solid var(--line);border-radius:10px;
  box-shadow:0 8px 24px rgba(0,0,0,.18);padding:4px;z-index:15;display:none}
.menu.flip{left:auto;right:0}
.menu.open{display:block}
.menu button{display:flex;align-items:center;gap:8px;width:100%;text-align:left;border:0;background:transparent;border-radius:7px;padding:8px 10px;font-size:14px}
.menu button:hover{background:var(--soft)}
.menu .chk{width:16px;flex:none;font-weight:700}
.menu .mh{font-size:11.5px;color:var(--muted);padding:6px 10px 2px}
.iconbtn svg{width:16px;height:16px;vertical-align:-3px}
.hits{list-style:none;padding:0;margin:4px 0}
.hits li{padding:8px;border-radius:10px;cursor:pointer}
.hits li:hover{background:var(--soft)}
.hits li b{display:block;font-size:13.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.hits li span{font-size:13px;color:var(--muted)}
.hits mark{background:color-mix(in srgb,var(--gemini) 30%,transparent);color:inherit;border-radius:3px}
.typing{display:flex;flex-direction:column;gap:0;margin:6px 0 2px;min-height:22px}
.typing .chips{display:flex;gap:10px;flex-wrap:wrap}
.bubble.draft .body::after{content:"";display:inline-block;width:7px;height:1em;margin-left:2px;vertical-align:-2px;background:currentColor;opacity:.55;animation:blink 1s steps(2) infinite}
@keyframes blink{50%{opacity:0}}
.atts{display:flex;flex-wrap:wrap;gap:6px;margin-top:6px}
.att{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:10px;padding:3px 8px;font-size:12.5px;color:inherit;text-decoration:none;max-width:100%}
.row.user .att{border-color:rgba(255,255,255,.25)}
.att .k{font-size:10px;font-weight:700;letter-spacing:.04em;opacity:.7;text-transform:uppercase}
.att span.n{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:200px}
.thumb{display:block;max-width:220px;max-height:220px;border-radius:10px;border:1px solid var(--line)}
.pending{display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px}
.pending:empty{display:none}
.pchip{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:10px;padding:3px 4px 3px 6px;font-size:12.5px;background:var(--bg)}
.pchip img{width:28px;height:28px;object-fit:cover;border-radius:6px}
.pchip button{border:0;background:transparent;color:var(--muted);font-size:15px;line-height:1;padding:2px 6px}
.pchip.up{opacity:.6}
.clip{border:1px solid var(--line);background:transparent;border-radius:12px;width:44px;height:44px;font-size:22px;line-height:1;color:var(--muted);flex:none}
.clip:hover{background:var(--soft)}
main.drop{outline:2px dashed var(--accent);outline-offset:-8px}
.tchip{font-size:12.5px;color:var(--muted);display:inline-flex;align-items:center;gap:6px}
.tchip b{font-weight:650}
.tchip.gpt b{color:var(--gpt)} .tchip.gemini b{color:var(--gemini)} .tchip.claude b{color:var(--claude)}
.dots span{display:inline-block;width:5px;height:5px;border-radius:50%;background:var(--muted);margin:0 1px;animation:b 1.2s infinite}
.dots span:nth-child(2){animation-delay:.15s}.dots span:nth-child(3){animation-delay:.3s}
@keyframes b{0%,80%,100%{opacity:.25;transform:translateY(0)}40%{opacity:1;transform:translateY(-3px)}}
footer{border-top:1px solid var(--line);background:var(--panel);padding:8px 12px;padding-bottom:max(8px,env(safe-area-inset-bottom))}
.lineup{display:flex;gap:6px;overflow-x:auto;padding-bottom:6px;scrollbar-width:none}
.lineup::-webkit-scrollbar{display:none}
.chip{flex:1 1 0;min-width:0;display:flex;align-items:center;gap:7px;border:1px solid var(--line);background:transparent;border-radius:12px;padding:4px 8px 4px 6px;text-align:left;max-width:250px}
@media (max-width:420px){.chip{gap:5px;padding:4px 6px 4px 5px}.chip .av{display:none}}
.chip:hover{background:var(--soft)}
.chip .av{width:22px;height:22px;font-size:9.5px;margin:0}
.chip .t{display:flex;flex-direction:column;line-height:1.2;min-width:0}
.chip .t b{font-size:12.5px}
.chip .t span{font-size:11.5px;color:var(--muted);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.chip.off{opacity:.5}
.chip.off .t b{text-decoration:line-through}
.chip.gpt.on{border-color:color-mix(in srgb,var(--gpt) 55%,var(--line))}
.chip.gemini.on{border-color:color-mix(in srgb,var(--gemini) 55%,var(--line))}
.chip.claude.on{border-color:color-mix(in srgb,var(--claude) 55%,var(--line))}
.seg{flex:none;display:flex;border:1px solid var(--line);border-radius:12px;overflow:hidden;align-self:stretch}
.seg button{border:0;background:transparent;padding:0 10px;font-size:12.5px;color:var(--muted)}
@media (max-width:420px){.seg button{padding:0 7px;font-size:12px}}
.seg button.on{background:var(--accent);color:var(--bg);font-weight:650}
.fullbtn{flex:none;border:1px solid var(--line);background:transparent;border-radius:12px;padding:0 10px;font-size:12.5px;color:var(--muted)}
.fullbtn.on{border-color:var(--err);color:var(--err);font-weight:650}
.badge{font-size:10.5px;font-weight:700;letter-spacing:.03em;border:1px solid currentColor;border-radius:5px;padding:0 4px;margin-left:2px}
.chip .st{width:7px;height:7px;border-radius:50%;background:var(--muted);flex:none}
.chip .st.ok{background:var(--ok)} .chip .st.bad{background:var(--err)}
.composer{display:flex;gap:8px;align-items:flex-end}
textarea{flex:1;resize:none;border:1px solid var(--line);border-radius:14px;padding:10px 12px;font:inherit;background:var(--bg);color:var(--ink);max-height:40vh;min-height:44px;outline:none}
textarea:focus{border-color:var(--accent)}
.send{border:0;background:var(--accent);color:var(--bg);border-radius:12px;padding:0 16px;height:44px;font-weight:650}
.actions{display:flex;gap:8px;align-items:center;margin-top:6px;flex-wrap:wrap}
.ghost{border:1px solid var(--line);background:transparent;border-radius:999px;padding:3px 11px;font-size:13px}
.ghost:hover{background:var(--soft)}
.stop{border-color:var(--err);color:var(--err)}
.spacer{flex:1}
.hint{font-size:11.5px;color:var(--muted)}
/* sheets */
.scrim{position:fixed;inset:0;background:rgba(0,0,0,.35);display:none;z-index:20}
.sheet{position:fixed;top:0;right:0;bottom:0;width:min(440px,100%);background:var(--panel);z-index:21;transform:translateX(100%);transition:transform .2s ease;display:flex;flex-direction:column;border-left:1px solid var(--line)}
.open > .scrim{display:block} .open > .sheet, .open > .pick{transform:none}
.phead{display:flex;align-items:center;gap:8px;padding:12px 16px;border-bottom:1px solid var(--line)}
.phead h2{flex:1;margin:0;font-size:16px}
.sheet .head{display:flex;align-items:center;gap:10px;padding:12px 16px;border-bottom:1px solid var(--line)}
.sheet .head h2{flex:1;margin:0;font-size:16px}
.sheet .content{overflow-y:auto;padding:12px 16px 30px}
.pick{position:fixed;left:0;right:0;bottom:0;margin:0 auto;max-width:520px;background:var(--panel);z-index:21;border-radius:18px 18px 0 0;border:1px solid var(--line);
  transform:translateY(105%);transition:transform .2s ease;max-height:88vh;display:flex;flex-direction:column;padding-bottom:env(safe-area-inset-bottom)}
@media (min-width:700px){.pick{bottom:auto;top:12vh;border-radius:18px}.pick{transform:translateY(-140%)}}
.sec{margin:14px 0 6px;font-size:12px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);font-weight:650}
.field{display:flex;flex-direction:column;gap:4px;margin:10px 0}
.field label{font-size:13px;color:var(--muted)}
.field .desc{font-size:12px;color:var(--muted)}
input[type=text],input[type=number],select{font:inherit;color:var(--ink);background:var(--bg);border:1px solid var(--line);border-radius:10px;padding:8px 10px;width:100%}
.switch{display:flex;align-items:center;gap:8px;font-size:14px}
.switch input{width:18px;height:18px}
.mini{border:1px solid var(--line);background:transparent;border-radius:8px;padding:4px 10px;font-size:12.5px;text-decoration:none;display:inline-block}
.mini:hover{background:var(--soft)}
.agentbox{border:1px solid var(--line);border-radius:14px;padding:10px 12px;margin:8px 0}
.agentbox .stat{font-size:12px;color:var(--muted);margin-top:6px;white-space:pre-wrap;overflow-wrap:anywhere}
.ok{color:var(--ok)} .bad{color:var(--err)}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.chats{list-style:none;padding:0;margin:6px 0}
.chats li{display:flex;gap:8px;align-items:center;padding:7px 8px;border-radius:10px;cursor:pointer}
.chats li:hover{background:var(--soft)}
.chats li.cur{background:var(--soft);font-weight:600}
.chats li span{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.chats li small{color:var(--muted)}
.toast{position:fixed;left:50%;bottom:130px;transform:translateX(-50%);background:var(--ink);color:var(--bg);padding:8px 14px;border-radius:10px;font-size:13px;opacity:0;transition:opacity .2s;pointer-events:none;z-index:30;max-width:90vw}
.toast.show{opacity:1}
.lock{max-width:420px;margin:20vh auto;text-align:center;color:var(--muted);padding:0 20px}
</style>
</head>
<body>
<header class="top">
  <h1 id="title">AI Group Chat<small id="subtitle">Your ChatGPT · Google AI Pro · Claude plans</small></h1>
  <button class="iconbtn" id="searchBtn" title="Search all threads" aria-label="Search all threads"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round"><circle cx="10.5" cy="10.5" r="6.5"/><path d="M15.5 15.5 21 21"/></svg></button>
  <button class="iconbtn" id="newBtn" title="New thread with the same lineup">New</button>
  <button class="iconbtn" id="setBtn" title="Settings">Settings</button>
</header>
<div class="brief" id="brief"><div class="wrap">
  <div class="bl"><label for="goalIn">Goal</label><input id="goalIn" maxlength="1000" placeholder="What we're building or solving (sent with every turn)" enterkeyhint="done"><button id="goalSave">Save</button><button id="goalClear">Clear</button></div>
  <div class="bl"><label for="steerIn">Steering</label><input id="steerIn" maxlength="1000" placeholder="How the AIs should behave or coordinate right now (optional)" enterkeyhint="done"><button id="steerSave">Save</button><button id="steerClear">Clear</button></div>
</div></div>
<main id="main"><div class="wrap" id="list"></div><div class="wrap"><div class="typing" id="typing"></div></div></main>
<footer>
  <div class="wrap">
    <div class="lineup" id="lineup" aria-label="This thread's lineup"></div>
    <div class="pending" id="pending"></div>
    <div class="composer">
      <button class="clip" id="clipBtn" title="Attach images, PDFs or text files (you can also paste or drop them)">+</button>
      <input type="file" id="fileIn" multiple hidden>
      <textarea id="input" rows="1" placeholder="Message the group…"></textarea>
      <button class="send" id="sendBtn">Send</button>
    </div>
    <div class="actions">
      <div class="split">
        <button class="main" id="discussBtn" title="Let the AIs answer each other">Keep discussing</button>
        <button class="arrow" id="discussArrow" title="How many rounds" aria-label="How many rounds" aria-haspopup="menu">▾</button>
        <div class="menu" id="discussMenu" role="menu"></div>
      </div>
      <div class="split">
        <button class="main" id="sumBtn" title="One AI sums up where the others agree and differ">Sum up</button>
        <button class="arrow" id="sumArrow" title="Who sums up" aria-label="Who sums up" aria-haspopup="menu">▾</button>
        <div class="menu" id="sumMenu" role="menu"></div>
      </div>
      <button class="ghost" id="cmpBtn" title="Blind test: the question in the box goes to one AI at two settings">Blind test</button>
      <button class="ghost" id="kidsBtn" title="Kids/school notes: Auto sends them only when your message mentions school topics">Kids notes: Auto</button>
      <button class="ghost stop" id="stopBtn" style="display:none">Stop</button>
      <span class="spacer"></span>
      <span class="hint" id="modeHint"></span>
    </div>
  </div>
</footer>

<!-- per-thread agent picker -->
<div id="pickRoot">
  <div class="scrim" id="pickScrim"></div>
  <section class="pick" aria-label="AI settings for this thread">
    <div class="phead">
      <span class="av" id="pkAv"></span><h2 id="pkTitle"></h2>
      <button class="iconbtn" id="pkDone">Done</button>
    </div>
    <div class="content" style="overflow-y:auto;padding:4px 16px 18px">
      <label class="switch" style="margin-top:12px"><input type="checkbox" id="pkOn"> <span id="pkOnLbl">In this thread</span></label>
      <div class="field"><label for="pkMode">Mode</label>
        <select id="pkMode"><option value="normal">Normal: chat assistant, like the web/desktop app</option><option value="cli">CLI: coding agent, as the CLI ships it</option></select>
        <div class="desc" id="pkModeDesc"></div></div>
      <label class="switch" id="pkWebWrap"><input type="checkbox" id="pkWeb"> <span>Web search</span></label>
      <div class="field" id="pkDirWrap"><label for="pkDir">Folder the CLI agents can read (this thread)</label>
        <input type="text" id="pkDir" placeholder="blank = empty sandbox folder · e.g. ~/ai-groupchat">
        <div class="desc">Read-only. Shared by every AI in CLI mode in this thread.</div></div>
      <div class="field"><label for="pkModel">Model / version</label><select id="pkModel"></select><div class="desc" id="pkModelDesc"></div></div>
      <div class="field" id="pkCustomWrap" style="display:none"><label for="pkCustom">Custom model id</label><input type="text" id="pkCustom" placeholder="exact id the CLI accepts"></div>
      <div class="field"><label for="pkEffort">Reasoning effort</label><select id="pkEffort"></select></div>
      <div class="field"><label>Speaking order</label><div style="display:flex;gap:8px"><button class="mini" id="pkUp">↑ Earlier</button><button class="mini" id="pkDown">↓ Later</button><span class="hint" id="pkPos" style="align-self:center"></span></div></div>
      <div class="desc hint" id="pkVia" style="margin-top:8px"></div>
      <div style="margin-top:10px"><button class="mini" id="pkRefresh">Refresh model list</button> <span class="hint" id="pkSrc"></span></div>
    </div>
  </section>
</div>

<!-- small dialogs: Retry, Blind test -->
<div id="dlgRoot">
  <div class="scrim" id="dlgScrim"></div>
  <section class="pick" aria-label="Dialog">
    <div class="phead"><h2 id="dlgTitle"></h2><button class="iconbtn" id="dlgClose">Cancel</button></div>
    <div class="content" id="dlgBody" style="overflow-y:auto;padding:4px 16px 18px"></div>
  </section>
</div>

<!-- search -->
<div id="searchRoot">
  <div class="scrim" id="searchScrim"></div>
  <aside class="sheet" aria-label="Search threads">
    <div class="head"><h2>Search threads</h2><button class="iconbtn" id="closeSearch">Done</button></div>
    <div class="content">
      <input type="text" id="searchIn" placeholder="Search every thread…" autocomplete="off">
      <div class="hint" id="searchInfo" style="margin:6px 2px"></div>
      <ul class="hits" id="hits"></ul>
    </div>
  </aside>
</div>

<!-- settings -->
<div id="sheetRoot">
  <div class="scrim" id="scrim"></div>
  <aside class="sheet" aria-label="Settings">
    <div class="head"><h2>Settings</h2><button class="iconbtn" id="closeSet">Done</button></div>
    <div class="content">
      <div class="sec">Chat</div>
      <div class="field"><label for="userName">Your name in the chat</label><input type="text" id="userName" maxlength="40"></div>
      <div class="grid2">
        <div class="field"><label for="mode">Turn mode</label>
          <select id="mode"><option value="sequential">Sequential</option><option value="parallel">Parallel</option></select>
          <div class="hint">Sequential: each AI reads the replies before it. Parallel: independent answers, faster.</div></div>
        <div class="field"><label for="style">Reply length</label>
          <select id="style"><option value="concise">Concise</option><option value="normal">Normal</option><option value="detailed">Detailed</option></select></div>
      </div>
      <div class="field"><label for="timeout">Per-reply timeout (seconds)</label><input type="number" id="timeout" min="30" max="1800" step="30"></div>
      <div class="field"><label for="memoAgent">When a thread gets long</label>
        <select id="memoAgent"><option value="claude">Claude summarizes the older part</option><option value="gpt">GPT summarizes the older part</option><option value="gemini">Gemini summarizes the older part</option><option value="off">Just drop the older part</option></select>
        <div class="hint">The AIs see about the last 16,000 characters of a thread. Older messages are condensed into a short summary they also see, so they aren't forgotten. It costs one extra low-effort reply each time about 3,000 more characters drop out.</div></div>

      <div class="sec">Shared memory</div>
      <label class="switch"><input type="checkbox" id="memOn"> <span>Send memory to all AIs with every reply</span></label>
      <div class="field"><label for="memText">Memory file</label>
        <textarea id="memText" rows="12" style="width:100%" placeholder="## ALWAYS&#10;...&#10;## KIDS&#10;..."></textarea>
        <div class="hint">Lines under ALWAYS go with every reply. Lines under KIDS go only when your message has a keyword below (or when you set Kids notes to On).</div></div>
      <div class="field"><label for="memKw">Keywords for KIDS (comma separated)</label><input type="text" id="memKw"></div>
      <div style="display:flex;gap:8px;align-items:center"><button class="mini" id="memSave">Save memory</button><span class="hint" id="memInfo"></span></div>

      <div class="sec">Blind tests</div>
      <div id="btStats" class="hint">No blind tests yet.</div>

      <div class="sec">CLIs &amp; sign-in</div>
      <div id="clis"></div>
      <button class="mini" id="healthBtn">Re-check</button>

      <div class="sec">Threads</div>
      <div style="display:flex;gap:8px;flex-wrap:wrap"><button class="mini" id="newBtn2">New thread</button><a class="mini" id="exportLink" href="#">Export this thread (.md)</a></div>
      <ul class="chats" id="chats"></ul>
      <p class="hint" id="ver"></p>
    </div>
  </aside>
</div>
<div class="toast" id="toast"></div>

<script>
(function(){
"use strict";
const $ = id => document.getElementById(id);
let TOKEN = "";
try{
  const u = new URL(location.href);
  const t = u.searchParams.get("t");
  if (t){ localStorage.setItem("gc_token", t); u.searchParams.delete("t"); history.replaceState(null, "", u.pathname + (u.search||"")); }
  TOKEN = t || localStorage.getItem("gc_token") || "";
}catch(e){ TOKEN = new URLSearchParams(location.search).get("t") || ""; }

let CFG = null, PANEL = null, MODELS = {}, since = 0, chatId = null, busy = false, pollTimer = null, polling = false, pickAid = null;
let REV = null, JUMP = null;   // thread revision (redraw when a message changes) · message to scroll to after a search
const NAMES = {gpt:"GPT", gemini:"Gemini", claude:"Claude"};
const INIT = {gpt:"GP", gemini:"Ge", claude:"Cl"};

function toast(msg){ const t=$("toast"); t.textContent=msg; t.classList.add("show"); clearTimeout(t._h); t._h=setTimeout(()=>t.classList.remove("show"),2800); }
async function api(method, path, body){
  const r = await fetch(path, {method, headers: {"X-Token": TOKEN, "Content-Type":"application/json"}, body: body ? JSON.stringify(body) : undefined});
  let d = {}; try{ d = await r.json(); }catch(e){}
  if (r.status === 401){ lockScreen(); throw new Error("auth"); }
  if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
  return d;
}
function lockScreen(){
  document.body.innerHTML = '<div class="lock"><h2 style="color:var(--ink)">Open the link from the terminal</h2><p>This page needs the access link that <code>groupchat.py</code> printed when it started (it ends with <code>?t=…</code>).</p></div>';
}

/* ---------- tiny safe markdown ---------- */
function esc(s){ return String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c])); }
function inline(s){
  s = esc(s);
  const codes = [];
  s = s.replace(/`([^`\n]+)`/g, (_,c)=>{ codes.push(c); return "\u0000"+(codes.length-1)+"\u0000"; });
  s = s.replace(/\*\*([^*\n]+)\*\*/g, "<strong>$1</strong>");
  s = s.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,!?:;]|$)/g, "$1<em>$2</em>");
  s = s.replace(/\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
  s = s.replace(/(^|[\s(])(https?:\/\/[^\s<)]+)/g, '$1<a href="$2" target="_blank" rel="noopener noreferrer">$2</a>');
  s = s.replace(/\u0000(\d+)\u0000/g, (_,i)=>"<code>"+codes[+i]+"</code>");
  return s;
}
function blocks(src){
  const lines = src.split("\n"); let html = "", para = [], list = null;
  const flushP = ()=>{ if(para.length){ html += "<p>"+para.map(inline).join("<br>")+"</p>"; para=[]; } };
  const flushL = ()=>{ if(list){ html += "<"+list.t+">"+list.items.map(i=>"<li>"+inline(i)+"</li>").join("")+"</"+list.t+">"; list=null; } };
  for (const raw of lines){
    const l = raw.replace(/\s+$/,""); let m;
    if (!l.trim()){ flushP(); flushL(); continue; }
    if ((m = l.match(/^#{1,6}\s+(.*)$/))){ flushP(); flushL(); html += "<h4>"+inline(m[1])+"</h4>"; continue; }
    if ((m = l.match(/^\s*[-*•]\s+(.*)$/))){ flushP(); if(!list||list.t!=="ul"){ flushL(); list={t:"ul",items:[]}; } list.items.push(m[1]); continue; }
    if ((m = l.match(/^\s*\d+[.)]\s+(.*)$/))){ flushP(); if(!list||list.t!=="ol"){ flushL(); list={t:"ol",items:[]}; } list.items.push(m[1]); continue; }
    flushL(); para.push(l);
  }
  flushP(); flushL(); return html;
}
function md(src){
  return String(src||"").split(/```/).map((p,i)=> i%2 ? "<pre><code>"+esc(p.replace(/^[\w+.#-]*\n/,""))+"</code></pre>" : blocks(p)).join("");
}

/* ---------- messages ---------- */
function fmtMeta(m){
  const b = [];
  if (m && m.model) b.push(m.model);
  if (m && m.effort) b.push(m.effort);
  if (m && m.secs != null) b.push(m.secs + "s");
  if (m && m.retry) b.push("retry " + m.retry);
  if (m && m.stopped) b.push("stopped");
  return b.join(" · ");
}
function addMsg(m){
  const list = $("list");
  const empty = list.querySelector(".empty"); if (empty) empty.remove();
  const meta = m.meta || {};
  if (m.kind === "system" || m.kind === "files"){ const d=document.createElement("div"); d.className="note"; d.dataset.seq=m.seq; d.textContent=m.text; list.appendChild(d); return; }
  if (m.kind === "pass"){
    const d=document.createElement("div"); d.className="note"; d.dataset.seq=m.seq;
    d.textContent=(NAMES[m.role]||m.role)+(meta.retrying ? " is answering again…" : " had nothing to add.");
    if (!meta.retrying){ const r=document.createElement("button"); r.textContent="retry"; r.title="Ask "+(NAMES[m.role]||m.role)+" again"; r.onclick=()=>openRetry(m); d.appendChild(r); }
    list.appendChild(d); return;
  }
  if (m.kind === "compare"){ list.appendChild(compareRow(m)); return; }
  const row = document.createElement("div"); const isUser = m.role === "user";
  row.className = "row " + (isUser ? "user" : "ai"); row.dataset.seq = m.seq;
  const b = document.createElement("div");
  b.className = "bubble" + (m.kind === "error" ? " error" : "") + (m.kind === "summary" ? " summary" : "") + (meta.retrying ? " retrying" : "");
  if (!isUser){
    const av = document.createElement("div"); av.className = "av " + m.role; av.textContent = INIT[m.role] || "?"; row.appendChild(av);
    const who = document.createElement("div"); who.className = "who " + m.role;
    who.innerHTML = esc(NAMES[m.role] || m.role) + (m.kind==="summary" ? ' <span class="badge" title="Sum up">SUM UP</span>' : "") + (meta.mode === "cli" ? ' <span class="badge" title="CLI agent mode">CLI</span>' : "") + (m.kind==="error" ? " · couldn't reply" : "") + ' <span class="m">'+esc(meta.retrying ? "answering again…" : fmtMeta(meta))+'</span>';
    b.appendChild(who);
  }
  const body = document.createElement("div"); body.className = "body";
  if (m.kind === "error") body.textContent = m.text;
  else if (!(isUser && m.text === "(attachments)" && (m.attachments||[]).length)) body.innerHTML = md(m.text);
  b.appendChild(body);
  if (isUser && meta.blind_test){ const t=document.createElement("div"); t.style.cssText="font-size:11.5px;opacity:.7;margin-top:4px"; t.textContent="Blind test · " + (NAMES[meta.blind_test]||meta.blind_test); b.appendChild(t); }
  if ((m.attachments||[]).length){
    const box = document.createElement("div"); box.className = "atts";
    for (const a of m.attachments){
      const url = fileUrl(a.id);
      const link = document.createElement("a"); link.href = url; link.target = "_blank"; link.rel = "noopener";
      if (a.kind === "image"){ link.innerHTML = '<img class="thumb" loading="lazy" alt="'+esc(a.name)+'" src="'+url+'">'; }
      else { link.className = "att"; link.innerHTML = '<span class="k">'+esc(a.kind === "other" ? "file" : a.kind)+'</span><span class="n">'+esc(a.name)+'</span><span class="k">'+fmtSize(a.size)+'</span>'; }
      box.appendChild(link);
    }
    b.appendChild(box);
  }
  const tools = document.createElement("div"); tools.className = "tools";
  if (!isUser && !meta.retrying && ["msg","error","summary"].includes(m.kind)){
    const r = document.createElement("button"); r.textContent = "↻"; r.title = "Retry: ask " + (NAMES[m.role]||m.role) + " again, optionally with another model or effort";
    r.onclick = ()=>openRetry(m); tools.appendChild(r);
  }
  if (m.kind !== "error"){
    const c = document.createElement("button"); c.textContent = "copy"; c.title = "Copy message";
    c.onclick = async ()=>{ try{ await navigator.clipboard.writeText(m.text); toast("Copied"); }catch(e){ toast("Copy failed"); } };
    tools.appendChild(c);
  }
  if (tools.children.length) b.appendChild(tools);
  if ((m.versions||[]).length){
    const det = document.createElement("details"); det.className = "vers";
    det.innerHTML = '<summary>' + m.versions.length + ' earlier version' + (m.versions.length > 1 ? "s" : "") + '</summary>' +
      m.versions.map((v,i)=>'<div class="old"><div>'+esc("v" + (i+1) + (fmtMeta(v.meta) ? " · " + fmtMeta(v.meta) : ""))+'</div>' +
        (v.kind === "pass" ? "<div>(had nothing to add)</div>" : v.kind === "error" ? '<div style="white-space:pre-wrap">'+esc(v.text)+'</div>' : '<div class="body">'+md(v.text)+'</div>') + '</div>').join("");
    b.appendChild(det);
  }
  row.appendChild(b); list.appendChild(row);
}
function compareRow(m){
  const meta = m.meta || {}, vs = meta.variants || [], order = meta.order || [0,1], vote = meta.vote;
  const voted = vote !== null && vote !== undefined;
  const row = document.createElement("div"); row.className = "row ai"; row.dataset.seq = m.seq;
  row.innerHTML = '<div class="av '+esc(m.role)+'">'+(INIT[m.role]||"?")+'</div>';
  const b = document.createElement("div"); b.className = "bubble cmpb";
  b.innerHTML = '<div class="who '+esc(m.role)+'">'+esc(NAMES[m.role]||m.role)+' <span class="badge">BLIND TEST</span> <span class="m">'+(voted ? "settings revealed" : "which answer is better?")+'</span></div>';
  const grid = document.createElement("div"); grid.className = "cmp";
  order.forEach((vi, pos)=>{
    const v = vs[vi] || {};
    const card = document.createElement("div");
    card.className = "ans" + (voted && vote === vi ? " win" : "") + (v.ok ? "" : " bad");
    const setting = (v.model || v.used_model || "default model") + " · " + (v.effort || "default effort") + (v.secs != null ? " · " + v.secs + "s" : "");
    card.innerHTML = '<h5>Answer ' + (pos+1) + (voted ? ' <span class="m">' + esc(setting) + (vote === vi ? " · your pick" : "") + '</span>' : "") + '</h5>' +
      '<div class="body">' + (v.ok ? md(v.text) : esc(v.text)) + '</div>';
    grid.appendChild(card);
  });
  b.appendChild(grid);
  const votes = document.createElement("div"); votes.className = "votes";
  if (!voted){
    for (const [pick, lbl] of [["1","1 is better"],["2","2 is better"],["tie","Tie"]]){
      const btn = document.createElement("button"); btn.className = "ghost"; btn.textContent = lbl;
      btn.onclick = async ()=>{ try{ await api("POST","/api/vote",{seq:m.seq, pick}); kick(); }catch(e){ if (e.message!=="auth") toast(e.message); } };
      votes.appendChild(btn);
    }
  } else {
    votes.innerHTML = '<span class="hint">' + (vote === "tie" ? "You called it a tie." : "") + ' Totals are in Settings → Blind tests.</span>';
  }
  b.appendChild(votes);
  row.appendChild(b);
  return row;
}
function showEmpty(){
  $("list").innerHTML = '<div class="empty"><h2>New thread</h2><p>Choose who is in this thread and which model each one uses: tap a name above the message box. <b>Normal</b> makes them chat assistants like the web and desktop apps. <b>CLI</b> runs them as coding agents that can read a folder you pick.</p><p>Each AI replies in turn and reads what the others said. Use <code>@gpt</code>, <code>@gemini</code> or <code>@claude</code> to ask one directly. <b>Keep discussing</b> lets them answer each other (▾ picks how many rounds). <b>Sum up</b> has one AI pull it together. <b>Blind test</b> sends your question to one AI at two settings and hides which is which. Tap <b>+</b>, paste, or drop files to share images, PDFs or text with all three.</p></div>';
}
function fileUrl(id){ return "/api/file?chat=" + encodeURIComponent(chatId) + "&id=" + encodeURIComponent(id) + "&t=" + encodeURIComponent(TOKEN); }
function fmtSize(n){ n = +n || 0; return n < 1024 ? n + " B" : n < 1048576 ? (n/1024).toFixed(0) + " KB" : (n/1048576).toFixed(1) + " MB"; }
function setDrafts(drafts, typing, job){
  drafts = drafts || {};
  const order = (PANEL && PANEL.order) || ["gpt","gemini","claude"];
  const ids = order.filter(a => drafts[a] || (typing||[]).includes(a));
  let chips = "", rows = "";
  for (const a of ids){
    const d = drafts[a] || {text:"", status:"", secs:0};
    const st = (d.status || (d.text ? "writing" : "thinking")) + (d.secs ? " · " + d.secs + "s" : "");
    if (d.text){
      rows += '<div class="row ai"><div class="av '+a+'">'+INIT[a]+'</div><div class="bubble draft"><div class="who '+a+'">'+esc(NAMES[a])+' <span class="m">'+esc(st)+'</span></div><div class="body">'+md(d.text)+'</div></div></div>';
    } else {
      chips += '<span class="tchip '+a+'"><b>'+esc(NAMES[a])+'</b> '+esc(st)+' <span class="dots"><span></span><span></span><span></span></span></span>';
    }
  }
  $("typing").innerHTML = (job ? '<div class="jobline">'+esc(job)+'</div>' : "") + rows + (chips ? '<div class="chips">'+chips+'</div>' : "");
}
function nearBottom(){ const el=$("main"); return el.scrollHeight - el.scrollTop - el.clientHeight < 160; }
function toBottom(){ const el=$("main"); el.scrollTop = el.scrollHeight; }
function setBusy(b){
  busy = b;
  $("stopBtn").style.display = b ? "" : "none";
  for (const id of ["discussBtn","discussArrow","sumBtn","sumArrow","cmpBtn","sendBtn","newBtn"]) $(id).disabled = b;
  if (b) closeMenus();
}

async function poll(){
  if (polling) return; polling = true; clearTimeout(pollTimer);
  try{
    const s = await api("GET", "/api/state?since=" + since);
    if (s.chat_id !== chatId){ chatId = s.chat_id; since = 0; REV = null; $("list").innerHTML = ""; polling = false; return poll(); }
    if (REV !== null && s.rev !== REV){      // a message changed in place (retry, vote): redraw, keep the scroll position
      const keep = $("main").scrollTop;
      REV = s.rev; since = 0; $("list").innerHTML = ""; polling = false;
      await poll(); $("main").scrollTop = keep; return;
    }
    REV = s.rev;
    const stick = nearBottom();
    if (since === 0 && !s.messages.length) showEmpty();
    for (const m of s.messages) addMsg(m);
    since = s.seq;
    $("title").firstChild.nodeValue = s.title || "AI Group Chat";
    if (JSON.stringify(s.panel) !== JSON.stringify(PANEL)){ PANEL = s.panel; renderLineup(); if (pickAid) renderPicker(); }
    renderBrief(s);
    if (s.busy && !busy && window.AIGCApp){ try{ AIGCApp.turnStarted(); }catch(e){} }   // Android app: "Replies ready" notification
    setDrafts(s.drafts, s.typing, s.job); setBusy(s.busy);
    if (stick) toBottom();
    if (JUMP != null){
      const el = document.querySelector('[data-seq="'+JUMP+'"]');
      if (el){ JUMP = null; el.scrollIntoView({block:"center"}); el.classList.add("flash"); setTimeout(()=>el.classList.remove("flash"), 3200); }
    }
    const streaming = Object.keys(s.drafts || {}).length > 0;
    pollTimer = setTimeout(()=>{ polling=false; poll(); }, streaming ? 400 : s.busy ? 700 : 2500);
  }catch(e){
    if (e.message !== "auth") pollTimer = setTimeout(()=>{ polling=false; poll(); }, 3000);
    return;
  }
  polling = false;
}
function kick(){ clearTimeout(pollTimer); polling = false; poll(); }

/* ---------- lineup (per thread) ---------- */
function modelLabel(aid, id){
  if (!id) return "default";
  const list = (MODELS[aid] && MODELS[aid].models) || [];
  const hit = list.find(m => m.id === id);
  return hit ? hit.label : id;
}
function statusClass(aid){
  const x = (CFG && CFG.health || {})[aid];
  if (!x) return "";
  if (!x.bin || x.auth_ok === false) return "bad";
  return "ok";
}
function renderLineup(){
  if (!PANEL) return;
  const box = $("lineup"); box.innerHTML = "";
  const modes = PANEL.order.map(a=>PANEL.agents[a].mode);
  const allMode = modes.every(m=>m===modes[0]) ? modes[0] : "mixed";
  const seg = document.createElement("div"); seg.className = "seg"; seg.title = "Normal = chat assistants like the web/desktop apps · CLI = coding agents";
  for (const [val, lbl] of [["normal","Normal"],["cli","CLI"]]){
    const b = document.createElement("button"); b.textContent = lbl; if (allMode === val) b.className = "on";
    b.onclick = ()=>setPanel({agents:Object.fromEntries(PANEL.order.map(a=>[a,{mode:val}]))});
    seg.appendChild(b);
  }
  box.appendChild(seg);
  const fa = document.createElement("button"); fa.className = "fullbtn" + (PANEL.full ? " on" : "");
  fa.textContent = PANEL.full ? "Full access" : "Read-only";
  fa.title = "Full access lets all three AIs run commands and edit files on this device on every turn in this thread";
  fa.onclick = ()=>{ if (!PANEL.full && !confirm("Give all three AIs full access in this thread? On every turn (one AI or several) they can run commands and edit files on this device without asking.")) return; setPanel({full: !PANEL.full}); };
  box.appendChild(fa);
  PANEL.order.forEach(a=>{
    const s = PANEL.agents[a];
    const btn = document.createElement("button");
    btn.className = "chip " + a + (s.enabled ? " on" : " off");
    btn.title = "Change " + NAMES[a] + " for this thread";
    const sub = s.enabled ? (s.mode === "cli" ? "CLI · " : "") + modelLabel(a, s.model) + (s.effort ? " · " + s.effort : "") : "off";
    btn.innerHTML = '<span class="av '+a+'">'+INIT[a]+'</span><span class="t"><b>'+esc(NAMES[a])+'</b><span>'+esc(sub)+'</span></span><span class="st '+statusClass(a)+'"></span>';
    btn.onclick = ()=>openPicker(a);
    box.appendChild(btn);
  });
  $("input").placeholder = "Message " + (PANEL.order.filter(a=>PANEL.agents[a].enabled).map(a=>NAMES[a]).join(", ") || "nobody (turn someone on)") + "…";
  $("modeHint").textContent = (CFG && CFG.mode === "parallel") ? "Parallel" : "Sequential";
}
/* ---------- Goal / Steering (per thread) ---------- */
let BRIEF = {goal:"", steering:""}, BRIEF_CHAT = null;
const BRIEF_IN = {goal:"goalIn", steering:"steerIn"};
function briefButtons(k){
  const el = $(BRIEF_IN[k]), dirty = el.value.trim() !== (BRIEF[k] || "");
  el.classList.toggle("dirty", dirty);
  $(k === "goal" ? "goalSave" : "steerSave").disabled = !dirty;
  $(k === "goal" ? "goalClear" : "steerClear").disabled = !el.value && !BRIEF[k];
}
function renderBrief(s){
  const newChat = s.chat_id !== BRIEF_CHAT;
  BRIEF_CHAT = s.chat_id;
  for (const k of ["goal","steering"]){
    const el = $(BRIEF_IN[k]), val = s[k] || "";
    // keep what you're typing unless the thread changed
    if (newChat || (document.activeElement !== el && !el.classList.contains("dirty"))) el.value = val;
    BRIEF[k] = val; briefButtons(k);
  }
}
async function saveBrief(k, val){
  try{ const d = await api("POST", "/api/brief", {[k]: val}); BRIEF = d; $(BRIEF_IN[k]).value = d[k]; briefButtons(k); toast(k === "goal" ? (d.goal ? "Goal saved" : "Goal cleared") : (d.steering ? "Steering saved" : "Steering cleared")); }
  catch(e){ if (e.message!=="auth") toast(e.message); }
}
for (const k of ["goal","steering"]){
  const el = $(BRIEF_IN[k]);
  el.oninput = ()=>briefButtons(k);
  el.onkeydown = e=>{ if (e.key === "Enter"){ e.preventDefault(); saveBrief(k, el.value); } else if (e.key === "Escape"){ el.value = BRIEF[k] || ""; briefButtons(k); } };
  $(k === "goal" ? "goalSave" : "steerSave").onclick = ()=>saveBrief(k, el.value);
  $(k === "goal" ? "goalClear" : "steerClear").onclick = ()=>saveBrief(k, "");
}
async function setPanel(patch){
  try{ const d = await api("POST", "/api/panel", patch); PANEL = d.panel; renderLineup(); if (pickAid) renderPicker(); }
  catch(e){ if (e.message!=="auth") toast(e.message); }
}
async function loadModels(force){
  try{
    if (force) await api("POST", "/api/models/refresh", {});
    for (let i=0;i<60;i++){
      const d = await api("GET", "/api/models");
      MODELS = d.models || {};
      if (!d.busy) break;
      await new Promise(r=>setTimeout(r, 1000));
    }
    renderLineup(); if (pickAid) renderPicker();
  }catch(e){}
}

/* ---------- picker ---------- */
function openPicker(aid){ pickAid = aid; renderPicker(); $("pickRoot").classList.add("open"); }
function closePicker(){ pickAid = null; $("pickRoot").classList.remove("open"); }
function effortsFor(aid, modelId){
  const cat = MODELS[aid] || {};
  const hit = (cat.models||[]).find(m => m.id === modelId);
  if (hit && hit.efforts && hit.efforts.length) return {list: hit.efforts, def: hit.default_effort || ""};
  return {list: cat.efforts || [], def: ""};
}
function renderPicker(){
  const a = pickAid; if (!a || !PANEL) return;
  const s = PANEL.agents[a], cat = MODELS[a] || {models:[], efforts:[]};
  $("pkAv").className = "av " + a; $("pkAv").textContent = INIT[a];
  $("pkTitle").textContent = NAMES[a] + " in this thread";
  $("pkOn").checked = !!s.enabled;
  $("pkMode").value = s.mode || "normal";
  const MODE_DESC = {
    gpt:   {normal:"Codex's coding-agent instructions are replaced with a plain chat-assistant prompt.", cli:"Codex as shipped: coding-agent prompt, read-only sandbox in the folder below."},
    gemini:{normal:"Runs as a custom Antigravity agent whose system prompt is a plain chat assistant.", cli:"Antigravity's default agent in the folder below; it can't change anything without approval."},
    claude:{normal:"Claude Code's system prompt is fully replaced with a chat-assistant prompt; no file or shell tools.", cli:"Claude Code as shipped, in the folder below; anything that would ask for permission is refused."}};
  $("pkModeDesc").textContent = MODE_DESC[a][s.mode || "normal"];
  $("pkWebWrap").style.display = a === "gemini" ? "none" : "";
  $("pkWeb").checked = s.web !== false;
  $("pkDirWrap").style.display = s.mode === "cli" ? "" : "none";
  if (document.activeElement !== $("pkDir")) $("pkDir").value = PANEL.workdir || "";
  const models = cat.models || [];
  const known = models.some(m => m.id === s.model);
  const sel = $("pkModel");
  sel.innerHTML = '<option value="">Default model</option>' +
    models.map(m => '<option value="'+esc(m.id)+'">'+esc(m.label)+(m.label!==m.id ? '  ('+esc(m.id)+')' : '')+'</option>').join("") +
    '<option value="__custom__">Custom…</option>';
  sel.value = !s.model ? "" : (known ? s.model : "__custom__");
  $("pkCustomWrap").style.display = (s.model && !known) || sel.value === "__custom__" ? "" : "none";
  $("pkCustom").value = known ? "" : (s.model || "");
  const hit = models.find(m => m.id === s.model);
  $("pkModelDesc").textContent = hit ? (hit.description || "") : (s.model ? "Passed to the CLI as-is." : "Whatever model the CLI is configured to use.");
  const ef = effortsFor(a, s.model);
  $("pkEffort").innerHTML = '<option value="">Default'+(ef.def ? " ("+esc(ef.def)+")" : "")+'</option>' + ef.list.map(e=>'<option value="'+esc(e)+'">'+esc(e)+'</option>').join("");
  $("pkEffort").value = ef.list.includes(s.effort) ? s.effort : "";
  if (s.effort && !ef.list.includes(s.effort)){ $("pkEffort").insertAdjacentHTML("beforeend", '<option value="'+esc(s.effort)+'">'+esc(s.effort)+'</option>'); $("pkEffort").value = s.effort; }
  const i = PANEL.order.indexOf(a);
  $("pkUp").disabled = i === 0; $("pkDown").disabled = i === PANEL.order.length - 1;
  $("pkPos").textContent = "speaks " + ["1st","2nd","3rd"][i];
  $("pkVia").textContent = (CFG && CFG.meta && CFG.meta[a] ? CFG.meta[a].via + " · runs " + CFG.meta[a].cli : "");
  $("pkSrc").textContent = cat.error ? cat.error : (cat.source ? "list from " + cat.source : "loading…");
  $("pkSrc").className = "hint" + (cat.error ? " bad" : "");
}

/* ---------- composer ---------- */
let PENDING = [];   // {local, name, kind, size, id?, preview?, uploading}
const MAX_MB = 25;
function renderPending(){
  const box = $("pending"); box.innerHTML = "";
  PENDING.forEach((f, i)=>{
    const c = document.createElement("span"); c.className = "pchip" + (f.uploading ? " up" : "");
    c.innerHTML = (f.preview ? '<img alt="" src="'+f.preview+'">' : "") + '<span>'+esc(f.name)+(f.uploading ? " · uploading…" : "")+'</span>';
    const x = document.createElement("button"); x.textContent = "×"; x.title = "Remove";
    x.onclick = ()=>{ if (f.preview) URL.revokeObjectURL(f.preview); PENDING.splice(i,1); renderPending(); };
    c.appendChild(x); box.appendChild(c);
  });
}
async function addFiles(list){
  for (const file of Array.from(list || [])){
    if (PENDING.length >= 6){ toast("Up to 6 attachments per message."); break; }
    if (file.size > MAX_MB*1024*1024){ toast(file.name + " is over " + MAX_MB + " MB."); continue; }
    const f = {name: file.name || "pasted-image.png", size: file.size, uploading: true,
               preview: (file.type||"").startsWith("image/") ? URL.createObjectURL(file) : ""};
    PENDING.push(f); renderPending();
    try{
      const r = await fetch("/api/upload", {method:"POST", headers:{"X-Token":TOKEN, "X-Filename":encodeURIComponent(f.name)}, body:file});
      const d = await r.json().catch(()=>({}));
      if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
      Object.assign(f, d, {uploading:false});
    }catch(e){ toast("Upload failed: " + e.message); PENDING.splice(PENDING.indexOf(f),1); }
    renderPending();
  }
}
async function send(){
  const ta = $("input"); const text = ta.value.trim();
  if (busy || (!text && !PENDING.length)) return;
  if (PENDING.some(f=>f.uploading)){ toast("Still uploading…"); return; }
  try{
    await api("POST", "/api/send", {text, attachments: PENDING.map(f=>f.id), kids: KIDS});
    clearComposer();
    kick();
  }catch(e){ if (e.message!=="auth") toast(e.message); }
}
function clearComposer(){
  const ta = $("input"); ta.value = ""; autosize();
  PENDING.forEach(f=>{ if (f.preview && f.preview.startsWith("blob:")) URL.revokeObjectURL(f.preview); }); PENDING = []; renderPending();
}

/* ---------- split buttons: Keep discussing ▾ / Sum up ▾ ---------- */
const ROUND_CHOICES = [[1,"1 round"],[2,"2 rounds"],[3,"3 rounds"],[5,"5 rounds"],[10,"10 rounds"],[0,"Unlimited (until Stop)"]];
function closeMenus(){ document.querySelectorAll(".menu.open").forEach(m=>m.classList.remove("open")); }
function toggleMenu(id){
  const m = $(id), was = m.classList.contains("open");
  closeMenus(); if (was) return;
  m.classList.remove("flip"); m.classList.add("open");
  if (m.getBoundingClientRect().right > innerWidth - 6) m.classList.add("flip");   // keep it on screen
}
function menuItem(checked, label, fn){
  const b = document.createElement("button"); b.setAttribute("role","menuitemradio"); b.setAttribute("aria-checked", String(checked));
  b.innerHTML = '<span class="chk">'+(checked ? "✓" : "")+'</span>'+esc(label);
  b.onclick = e=>{ e.stopPropagation(); closeMenus(); fn(); };
  return b;
}
function curRounds(){ const n = CFG ? CFG.discuss_rounds : 1; return (n === 0 || n > 0) ? n : 1; }
function renderDiscuss(){
  const n = curRounds();
  $("discussBtn").textContent = "Keep discussing" + (n === 0 ? " ∞" : n > 1 ? " ×" + n : "");
  $("discussBtn").title = n === 0 ? "The AIs keep answering each other until you press Stop or nobody has anything new"
                                  : "The AIs answer each other for " + n + " round" + (n > 1 ? "s" : "");
  const menu = $("discussMenu"); menu.innerHTML = '<div class="mh">Keep discussing for</div>';
  for (const [v, lbl] of ROUND_CHOICES) menu.appendChild(menuItem(v === n, lbl, ()=>discuss(v)));
}
async function discuss(rounds){
  const n = rounds === undefined ? curRounds() : rounds;
  try{ await api("POST", "/api/discuss", {rounds: n}); if (CFG) CFG.discuss_rounds = n; renderDiscuss(); kick(); }
  catch(e){ if (e.message!=="auth") toast(e.message); }
}
function curSummarizer(){ return (CFG && CFG.summary_agent) || "claude"; }
function renderSum(){
  const a = curSummarizer();
  $("sumBtn").title = NAMES[a] + " sums up where the others agree and differ, then gives one answer";
  const menu = $("sumMenu"); menu.innerHTML = '<div class="mh">Who sums up</div>';
  for (const x of ["gpt","gemini","claude"]) menu.appendChild(menuItem(x === a, NAMES[x], ()=>sumUp(x)));
}
async function sumUp(aid){
  const a = aid || curSummarizer();
  try{ await api("POST", "/api/summary", {aid: a}); if (CFG) CFG.summary_agent = a; renderSum(); kick(); }
  catch(e){ if (e.message!=="auth") toast(e.message); }
}

/* ---------- dialogs: Retry, Blind test ---------- */
function openDlg(title, html){ closeMenus(); $("dlgTitle").textContent = title; $("dlgBody").innerHTML = html; $("dlgRoot").classList.add("open"); }
function closeDlg(){ $("dlgRoot").classList.remove("open"); }
function modelOptions(aid, current){
  const models = (MODELS[aid] && MODELS[aid].models) || [];
  let h = '<option value="">Default model</option>' + models.map(m=>'<option value="'+esc(m.id)+'">'+esc(m.label)+'</option>').join("");
  if (current && !models.some(m=>m.id === current)) h += '<option value="'+esc(current)+'">'+esc(current)+'</option>';
  return h;
}
function fillEfforts(sel, aid, modelId, want){
  const ef = effortsFor(aid, modelId);
  sel.innerHTML = '<option value="">Default'+(ef.def ? " ("+esc(ef.def)+")" : "")+'</option>' + ef.list.map(e=>'<option value="'+esc(e)+'">'+esc(e)+'</option>').join("");
  if (want && !ef.list.includes(want)) sel.insertAdjacentHTML("beforeend", '<option value="'+esc(want)+'">'+esc(want)+'</option>');
  sel.value = want || "";
  return ef.list;
}
function openRetry(m){
  if (busy){ toast("Wait until the AIs finish, or press Stop."); return; }
  const a = m.role, s = (PANEL && PANEL.agents[a]) || {model:"", effort:""};
  openDlg("Retry " + (NAMES[a]||a),
    '<p class="hint" style="margin:10px 0 4px">'+esc(NAMES[a]||a)+' answers again from the same point in the chat. The current reply stays as an earlier version.</p>' +
    '<div class="field"><label for="rtModel">Model / version</label><select id="rtModel">'+modelOptions(a, s.model)+'</select></div>' +
    '<div class="field"><label for="rtEffort">Reasoning effort</label><select id="rtEffort"></select></div>' +
    '<div style="margin-top:12px"><button class="send" id="rtGo" style="height:40px">Retry</button></div>');
  $("rtModel").value = s.model || "";
  fillEfforts($("rtEffort"), a, s.model, s.effort);
  $("rtModel").onchange = ()=>fillEfforts($("rtEffort"), a, $("rtModel").value, "");
  $("rtGo").onclick = async ()=>{
    try{ await api("POST","/api/retry",{seq:m.seq, model:$("rtModel").value, effort:$("rtEffort").value}); closeDlg(); kick(); }
    catch(e){ if (e.message!=="auth") toast(e.message); }
  };
}
function openCompare(){
  if (busy){ toast("Wait until the AIs finish, or press Stop."); return; }
  if (!$("input").value.trim() && !PENDING.length){ toast("Write the question to test in the message box first."); $("input").focus(); return; }
  if (PENDING.some(f=>f.uploading)){ toast("Still uploading…"); return; }
  const first = (PANEL && PANEL.order.find(a=>PANEL.agents[a].enabled)) || "gpt";
  const side = k=>'<div><div class="sec" style="margin-top:6px">Setting '+k.toUpperCase()+'</div><div class="field"><label for="cmpM'+k+'">Model</label><select id="cmpM'+k+'"></select></div><div class="field"><label for="cmpE'+k+'">Effort</label><select id="cmpE'+k+'"></select></div></div>';
  openDlg("Blind test",
    '<p class="hint" style="margin:10px 0 4px">Your message goes to one AI twice, with two settings. You see Answer 1 and Answer 2 without labels, pick the better one, and then the settings are revealed. Blind tests run read-only.</p>' +
    '<div class="field"><label for="cmpAi">AI</label><select id="cmpAi">'+["gpt","gemini","claude"].map(a=>'<option value="'+a+'">'+NAMES[a]+'</option>').join("")+'</select></div>' +
    '<div class="grid2">' + side("a") + side("b") + '</div>' +
    '<div style="margin-top:12px"><button class="send" id="cmpGo" style="height:40px">Run blind test</button></div>');
  const fill = ()=>{
    const a = $("cmpAi").value, s = PANEL.agents[a];
    for (const k of ["a","b"]){ $("cmpM"+k).innerHTML = modelOptions(a, s.model); $("cmpM"+k).value = s.model || ""; }
    const list = fillEfforts($("cmpEa"), a, s.model, s.effort);
    fillEfforts($("cmpEb"), a, s.model, list.length ? list[list.length-1] : "");   // default: same model, top effort
    if ($("cmpEa").value === $("cmpEb").value && list.length > 1) $("cmpEa").value = list[0];
  };
  $("cmpAi").value = first; fill();
  $("cmpAi").onchange = fill;
  for (const k of ["a","b"]) $("cmpM"+k).onchange = ()=>fillEfforts($("cmpE"+k), $("cmpAi").value, $("cmpM"+k).value, "");
  $("cmpGo").onclick = async ()=>{
    const body = {text: $("input").value.trim(), attachments: PENDING.map(f=>f.id), kids: KIDS, aid: $("cmpAi").value,
                  a: {model: $("cmpMa").value, effort: $("cmpEa").value}, b: {model: $("cmpMb").value, effort: $("cmpEb").value}};
    try{ await api("POST", "/api/compare", body); closeDlg(); clearComposer(); kick(); }
    catch(e){ if (e.message!=="auth") toast(e.message); }
  };
}

/* ---------- search ---------- */
let searchTimer = null;
function openSearch(){ closeMenus(); $("searchRoot").classList.add("open"); setTimeout(()=>$("searchIn").focus(), 60); }
function closeSearch(){ $("searchRoot").classList.remove("open"); }
async function runSearch(){
  const q = $("searchIn").value.trim();
  if (q.length < 2){ $("hits").innerHTML = ""; $("searchInfo").textContent = q ? "Type at least 2 characters." : ""; return; }
  try{
    const d = await api("GET", "/api/search?q=" + encodeURIComponent(q));
    if (q !== $("searchIn").value.trim()) return;   // a newer search is on its way
    const n = d.hits.length;
    $("searchInfo").textContent = n ? (n >= 50 ? "50+ matches" : n + (n > 1 ? " matches" : " match")) : "No matches.";
    const re = new RegExp(esc(q).replace(/[.*+?^${}()|[\]\\]/g, "\\$&"), "ig");
    $("hits").innerHTML = "";
    for (const h of d.hits){
      const li = document.createElement("li");
      const who = h.role === "user" ? (CFG.user_name || "You") : h.role === "title" ? "Thread title" : (NAMES[h.role] || h.role);
      const when = h.ts ? new Date(h.ts*1000).toLocaleDateString() : "";
      li.innerHTML = '<b>'+esc(h.title)+'</b><span>'+esc(who)+(when ? " · " + esc(when) : "")+': '+esc(h.snippet).replace(re, s=>'<mark>'+s+'</mark>')+'</span>';
      li.onclick = ()=>jumpTo(h);
      $("hits").appendChild(li);
    }
  }catch(e){ if (e.message!=="auth") toast(e.message); }
}
async function jumpTo(h){
  if (h.chat !== chatId){
    try{ await api("POST", "/api/open", {id: h.chat}); }catch(e){ toast("Can't switch threads while the AIs are replying."); return; }
  }
  JUMP = h.seq; closeSearch(); closeSheet(); kick();
}

/* ---------- blind-test totals ---------- */
async function loadBlindStats(){
  try{
    const d = await api("GET", "/api/blindtests");
    const box = $("btStats");
    if (!d.groups.length){ box.textContent = "No blind tests yet. Write a question, then tap Blind test."; return; }
    box.innerHTML = d.groups.map(g=>'<div class="agentbox"><b>'+esc(NAMES[g.aid]||g.aid)+'</b> · '+g.tests+' test'+(g.tests > 1 ? "s" : "")+
      '<div class="stat">'+g.settings.map(s=>esc(s)+": "+g.wins[s]+" win"+(g.wins[s] === 1 ? "" : "s")).join("\n")+(g.ties ? "\nTies: " + g.ties : "")+'</div></div>').join("");
  }catch(e){}
}

/* ---------- Android app: files and text shared into the app ---------- */
window.aigcShared = function(p){
  try{
    p = p || {};
    if (p.text){ const ta = $("input"); ta.value = (ta.value ? ta.value + "\n" : "") + p.text; autosize(); }
    for (const f of (p.files || [])){
      if (PENDING.length >= 6){ toast("Up to 6 attachments per message."); break; }
      PENDING.push({id: f.id, name: f.name, kind: f.kind, size: f.size, uploading: false, preview: f.kind === "image" ? fileUrl(f.id) : ""});
    }
    renderPending();
    if ((p.errors || []).length) toast(p.errors.join(" · "));
    $("input").focus();
  }catch(e){}
};
function autosize(){ const ta=$("input"); ta.style.height="auto"; ta.style.height=Math.min(ta.scrollHeight, innerHeight*0.4)+"px"; }

/* ---------- settings ---------- */
let KIDS = "auto";
function cycleKids(){
  KIDS = KIDS === "auto" ? "on" : KIDS === "on" ? "off" : "auto";
  $("kidsBtn").textContent = "Kids notes: " + KIDS.charAt(0).toUpperCase() + KIDS.slice(1);
}
async function loadMemory(){
  try{ const d = await api("GET", "/api/memory"); $("memText").value = d.text; $("memInfo").textContent = d.text.length + " / " + d.max + " characters"; }
  catch(e){ if (e.message!=="auth") toast(e.message); }
}
async function saveMemory(){
  try{
    await api("POST", "/api/memory", {text: $("memText").value});
    await saveCfg({memory_keywords: $("memKw").value.split(",").map(x=>x.trim()).filter(Boolean)});
    toast("Memory saved."); loadMemory();
  }catch(e){ if (e.message!=="auth") toast(e.message); }
}
function openSheet(){ closeMenus(); $("sheetRoot").classList.add("open"); renderSettings(); loadChats(); loadMemory(); loadBlindStats(); }
function closeSheet(){ $("sheetRoot").classList.remove("open"); }
function statLine(aid){
  const x = (CFG.health||{})[aid];
  if (!x) return CFG.health_busy ? "Checking…" : "Not checked yet.";
  if (!x.bin) return '<span class="bad">CLI not found on PATH.</span> Install it or set its path.';
  let s = "Path: " + esc(x.bin) + (x.version ? "\nVersion: " + esc(x.version) : "");
  if (x.auth) s += "\nSign-in: " + (x.auth_ok === true ? '<span class="ok">' : x.auth_ok === false ? '<span class="bad">' : "<span>") + esc(x.auth) + "</span>";
  return s;
}
function renderSettings(){
  $("userName").value = CFG.user_name; $("mode").value = CFG.mode; $("style").value = CFG.style; $("timeout").value = CFG.timeout_sec;
  $("memOn").checked = CFG.memory_on !== false; $("memKw").value = (CFG.memory_keywords||[]).join(", ");
  $("memoAgent").value = CFG.memo_agent || "claude";
  $("ver").textContent = "v" + CFG.version;
  $("exportLink").href = "/api/export?t=" + encodeURIComponent(TOKEN);
  const box = $("clis"); box.innerHTML = "";
  ["gpt","gemini","claude"].forEach(a=>{
    const meta = CFG.meta[a];
    const d = document.createElement("div"); d.className = "agentbox";
    d.innerHTML = '<div style="display:flex;gap:8px;align-items:center"><span class="av '+a+'" style="width:22px;height:22px;font-size:9.5px">'+INIT[a]+'</span><b>'+esc(meta.name)+'</b><span class="hint">'+esc(meta.via)+'</span></div>'+
      '<input type="text" style="margin-top:8px" data-bin placeholder="Path to '+esc(meta.cli)+' (blank = find on PATH)" value="'+esc(CFG.bins[a]||"")+'">'+
      '<div class="stat">'+statLine(a)+'</div>';
    d.querySelector("[data-bin]").onchange = e=>saveCfg({bins:{[a]:e.target.value}}).then(()=>{ checkHealth(); loadModels(true); });
    box.appendChild(d);
  });
}
async function saveCfg(patch){
  try{ CFG = await api("POST", "/api/config", patch); renderSettings(); renderLineup(); renderDiscuss(); renderSum(); }
  catch(e){ if (e.message!=="auth") toast(e.message); }
}
async function checkHealth(){
  try{ await api("POST", "/api/health", {}); }catch(e){ return; }
  for (let i=0;i<45;i++){
    await new Promise(r=>setTimeout(r, 1000));
    try{ CFG = await api("GET", "/api/config"); }catch(e){ return; }
    if (!CFG.health_busy) break;
  }
  renderLineup(); if ($("sheetRoot").classList.contains("open")) renderSettings();
}
async function loadChats(){
  try{
    const d = await api("GET", "/api/chats"); $("chats").innerHTML = "";
    for (const c of d.chats.slice(0, 60)){
      const li = document.createElement("li"); if (c.id === d.current) li.className = "cur";
      const when = c.created ? new Date(c.created*1000).toLocaleDateString() : "";
      li.innerHTML = "<span>"+esc(c.title)+"</span><small>"+esc(when)+" · "+c.count+"</small>";
      li.onclick = async ()=>{ try{ await api("POST","/api/open",{id:c.id}); closeSheet(); kick(); }catch(e){ toast("Can't switch while the AIs are replying."); } };
      $("chats").appendChild(li);
    }
  }catch(e){}
}
async function newChat(){
  try{ await api("POST", "/api/new", {}); closeSheet(); kick(); }catch(e){ toast("Can't start a new thread while the AIs are replying."); }
}

/* ---------- wire up ---------- */
async function init(){
  if (!TOKEN){ lockScreen(); return; }
  try{ CFG = await api("GET", "/api/config"); }catch(e){ if (e.message!=="auth") toast(e.message); return; }
  $("sendBtn").onclick = send;
  $("discussBtn").onclick = ()=>discuss();
  $("discussArrow").onclick = e=>{ e.stopPropagation(); renderDiscuss(); toggleMenu("discussMenu"); };
  $("sumBtn").onclick = ()=>sumUp();
  $("sumArrow").onclick = e=>{ e.stopPropagation(); renderSum(); toggleMenu("sumMenu"); };
  $("cmpBtn").onclick = openCompare;
  document.addEventListener("click", e=>{ if (!e.target.closest(".split")) closeMenus(); });
  $("searchBtn").onclick = openSearch; $("closeSearch").onclick = closeSearch; $("searchScrim").onclick = closeSearch;
  $("searchIn").addEventListener("input", ()=>{ clearTimeout(searchTimer); searchTimer = setTimeout(runSearch, 300); });
  $("dlgClose").onclick = closeDlg; $("dlgScrim").onclick = closeDlg;
  $("memoAgent").onchange = e=>saveCfg({memo_agent: e.target.value});
  renderDiscuss(); renderSum();
  $("stopBtn").onclick = async ()=>{ try{ await api("POST","/api/stop",{}); kick(); }catch(e){} };
  $("setBtn").onclick = openSheet; $("closeSet").onclick = closeSheet; $("scrim").onclick = closeSheet;
  $("newBtn").onclick = newChat; $("newBtn2").onclick = newChat;
  $("healthBtn").onclick = ()=>{ CFG.health_busy = true; renderSettings(); checkHealth(); };
  $("userName").onchange = e=>saveCfg({user_name:e.target.value});
  $("memOn").onchange = e=>saveCfg({memory_on:e.target.checked});
  $("memSave").onclick = saveMemory; $("kidsBtn").onclick = cycleKids;
  $("mode").onchange = e=>saveCfg({mode:e.target.value});
  $("style").onchange = e=>saveCfg({style:e.target.value});
  $("timeout").onchange = e=>saveCfg({timeout_sec:+e.target.value||300});
  // picker
  $("pkDone").onclick = closePicker; $("pickScrim").onclick = closePicker;
  $("pkOn").onchange = e=>setPanel({agents:{[pickAid]:{enabled:e.target.checked}}});
  $("pkMode").onchange = e=>setPanel({agents:{[pickAid]:{mode:e.target.value}}});
  $("pkWeb").onchange = e=>setPanel({agents:{[pickAid]:{web:e.target.checked}}});
  $("pkDir").onchange = e=>setPanel({workdir:e.target.value.trim()});
  $("pkModel").onchange = e=>{
    const v = e.target.value;
    if (v === "__custom__"){ $("pkCustomWrap").style.display = ""; $("pkCustom").focus(); return; }
    setPanel({agents:{[pickAid]:{model:v, effort:""}}});
  };
  $("pkCustom").onchange = e=>setPanel({agents:{[pickAid]:{model:e.target.value.trim(), effort:""}}});
  $("pkEffort").onchange = e=>setPanel({agents:{[pickAid]:{effort:e.target.value}}});
  const move = dir=>{ const o = PANEL.order.slice(); const i = o.indexOf(pickAid), j = i+dir; if (j<0||j>=o.length) return; [o[i],o[j]]=[o[j],o[i]]; setPanel({order:o}); };
  $("pkUp").onclick = ()=>move(-1); $("pkDown").onclick = ()=>move(1);
  $("pkRefresh").onclick = ()=>{ $("pkSrc").textContent = "refreshing…"; loadModels(true); };
  document.addEventListener("keydown", e=>{ if (e.key === "Escape"){ closeMenus(); closeDlg(); closeSearch(); closePicker(); closeSheet(); } });
  const ta = $("input");
  $("clipBtn").onclick = ()=>$("fileIn").click();
  $("fileIn").onchange = e=>{ addFiles(e.target.files); e.target.value = ""; };
  ta.addEventListener("paste", e=>{ const fs = e.clipboardData && e.clipboardData.files; if (fs && fs.length){ e.preventDefault(); addFiles(fs); } });
  const mainEl = $("main");
  mainEl.addEventListener("dragover", e=>{ e.preventDefault(); mainEl.classList.add("drop"); });
  mainEl.addEventListener("dragleave", ()=>mainEl.classList.remove("drop"));
  mainEl.addEventListener("drop", e=>{ e.preventDefault(); mainEl.classList.remove("drop"); addFiles(e.dataTransfer.files); });
  ta.addEventListener("input", autosize);
  ta.addEventListener("keydown", e=>{ if (e.key === "Enter" && !e.shiftKey && !e.isComposing && matchMedia("(hover:hover)").matches){ e.preventDefault(); send(); } });
  poll();
  loadModels(false);
  if (CFG.health_busy || !Object.keys(CFG.health||{}).length) checkHealth();
}
init();
})();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
