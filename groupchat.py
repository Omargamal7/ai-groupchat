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
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "1.2.1"

APP_DIR = Path(os.environ.get("AI_GROUPCHAT_HOME", str(Path.home() / ".ai-groupchat")))
CHATS_DIR = APP_DIR / "chats"
WORK_DIR = APP_DIR / "workdir"   # empty folder the CLIs run in (no project files to poke at)
TMP_DIR = APP_DIR / "tmp"
CONFIG_PATH = APP_DIR / "config.json"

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
    "gemini": ["low", "medium", "high"],                      # agy --effort (Antigravity CLI headless docs)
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
#   cli    - the coding agent exactly as the CLI ships it, with read-only access to a folder you choose
MODES = ("normal", "cli")

NORMAL_BASE = {
    "gpt": "You are GPT, a helpful and knowledgeable general-purpose AI assistant made by OpenAI.",
    "gemini": "You are Gemini, a helpful and knowledgeable general-purpose AI assistant made by Google.",
    "claude": "You are Claude, a helpful and knowledgeable general-purpose AI assistant made by Anthropic.",
}
NORMAL_COMMON = (
    "You are chatting with people in a conversational app, the way the consumer chat apps work. "
    "You are not a coding agent and you are not working on a codebase. Be clear, direct and friendly, and use "
    "Markdown only when it helps. Do not run shell commands, read or write files, or plan code changes; if someone "
    "asks for code, just write it in your reply."
)
WEB_ON = "When a question depends on current or fast-changing information, search the web and say what you found."
WEB_OFF = "You have no web access in this chat; say so when a question needs up-to-date information."
GEMINI_AGENT_NAME = "groupchat-normal"

DEFAULT_PANEL = {
    "order": ["gpt", "gemini", "claude"],
    "agents": {a: {"enabled": True, "model": "", "effort": "", "mode": "normal", "web": True} for a in AGENT_IDS},
    "workdir": "",   # folder the CLI-mode agents can read (blank = empty sandbox folder)
}

DEFAULT_CONFIG = {
    "user_name": "Omar",
    "bins": {a: "" for a in AGENT_IDS},   # custom CLI paths (blank = find on PATH)
    "mode": "sequential",                 # sequential: each AI sees the replies before it; parallel: independent
    "style": "concise",
    "timeout_sec": 300,
    "history_chars": 16000,               # newest part of the chat sent to each AI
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
    return out


def write_support_files():
    """Normal-mode instruction files: Codex base instructions and an Antigravity custom agent."""
    pdir = APP_DIR / "prompts"
    pdir.mkdir(parents=True, exist_ok=True)
    for web, line in (("web", WEB_ON), ("noweb", WEB_OFF)):
        (pdir / f"gpt-normal-{web}.md").write_text(f"{NORMAL_BASE['gpt']}\n{NORMAL_COMMON}\n{line}\n", encoding="utf-8")
    adir = WORK_DIR / ".agents" / "agents" / GEMINI_AGENT_NAME
    adir.mkdir(parents=True, exist_ok=True)
    (adir / "agent.md").write_text(
        "---\n"
        f"name: {GEMINI_AGENT_NAME}\n"
        "description: General-purpose chat assistant used by the AI Group Chat app (not a coding agent).\n"
        "mainAgent: true\n"
        "subagent: false\n"
        "model: inherit\n"
        "---\n"
        f"{NORMAL_BASE['gemini']}\n{NORMAL_COMMON}\n", encoding="utf-8")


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

    @property
    def path(self) -> Path:
        return CHATS_DIR / f"{self.id}.json"

    def add(self, role, text, kind="msg", meta=None) -> dict:
        self.seq += 1
        m = {"seq": self.seq, "role": role, "kind": kind, "text": text, "ts": time.time(), "meta": meta or {}}
        self.messages.append(m)
        if not self.title and role == "user" and kind == "msg":
            self.title = re.sub(r"\s+", " ", text).strip()[:70]
        self.save()
        return m

    def save(self) -> None:
        atomic_write_json(self.path, {"id": self.id, "title": self.title, "created": self.created,
                                      "seq": self.seq, "panel": self.panel, "messages": self.messages})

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
    """Runs the CLI calls and lets the UI cancel them."""

    def __init__(self):
        self.procs = {}
        self.lock = threading.Lock()
        self.cancel = threading.Event()

    def call(self, aid, cmd, stdin_text, timeout, cwd):
        kw = dict(stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(cwd), env=child_env(aid),
                  text=True, encoding="utf-8", errors="replace")
        if IS_WIN:
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        try:
            proc = subprocess.Popen(cmd, **kw)
        except OSError as e:
            return {"rc": None, "out": "", "err": f"Could not start {cmd[0]}: {e}", "timed_out": False}
        with self.lock:
            self.procs[aid] = proc
        timed_out = False
        try:
            out, err = proc.communicate(stdin_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            kill_tree(proc)
            out, err = proc.communicate()
        finally:
            with self.lock:
                self.procs.pop(aid, None)
        return {"rc": proc.returncode, "out": out or "", "err": err or "", "timed_out": timed_out}

    def stop_all(self):
        self.cancel.set()
        with self.lock:
            procs = list(self.procs.values())
        for p in procs:
            kill_tree(p)


def run_gpt(runner, binp, sel, cwd, rules, convo, timeout):
    TMP_DIR.mkdir(parents=True, exist_ok=True)
    fd, last_path = tempfile.mkstemp(dir=str(TMP_DIR), prefix="codex-last-", suffix=".txt")
    os.close(fd)
    cmd = [binp, "exec", "--skip-git-repo-check", "--ephemeral", "--sandbox", "read-only",
           "--color", "never", "-C", str(cwd), "-o", last_path]
    if sel["model"]:
        cmd += ["-m", sel["model"]]
    if sel["effort"]:
        cmd += ["-c", f'model_reasoning_effort="{sel["effort"]}"']
    cmd += ["-c", 'web_search="live"' if sel["web"] else 'web_search="disabled"']
    if sel["mode"] == "normal":
        # replace Codex's built-in coding-agent instructions with a plain chat-assistant prompt
        cmd += ["-c", "model_instructions_file=" + json.dumps(gpt_instructions_file(sel["web"]))]
    cmd.append("-")  # prompt comes from stdin
    r = runner.call("gpt", cmd, rules + "\n\n" + convo, timeout, cwd)
    try:
        text = Path(last_path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        text = ""
    finally:
        try:
            os.remove(last_path)
        except OSError:
            pass
    meta = {}
    m = re.search(r"^model:\s*(\S+)", r["err"], re.M)
    if m:
        meta["model"] = m.group(1)
    m = re.search(r"^reasoning effort:\s*(\S+)", r["err"], re.M)
    if m and m.group(1) != "none":
        meta["effort"] = m.group(1)
    if r["rc"] == 0 and text:
        return {"ok": True, "text": text, "meta": meta}
    errs = [l.strip() for l in r["err"].splitlines() if l.strip().startswith("ERROR")]
    detail = errs[-1] if errs else tail(r["err"] or r["out"])
    if "Not logged in" in (r["err"] + r["out"]) or "401" in detail:
        detail += "\n→ Sign in once:  codex   (choose “Sign in with ChatGPT”)"
    return {"ok": False, "error": detail or f"codex exited with code {r['rc']}", "timed_out": r["timed_out"], "meta": meta}


def _agy_once(runner, binp, sel, cwd, prompt, timeout, agent):
    cmd = [binp, "--output-format", "json"]
    if agent:
        cmd += ["--agent", agent]
    if sel["model"]:
        cmd += ["--model", sel["model"]]
    if sel["effort"]:
        cmd += ["--effort", sel["effort"]]
    cmd += ["-p", prompt]  # agy takes the prompt from -p; stdin stays closed
    return runner.call("gemini", cmd, None, timeout, cwd)


def run_gemini(runner, binp, sel, cwd, rules, convo, timeout):
    prompt = rules + "\n\n" + convo
    agent = GEMINI_AGENT_NAME if sel["mode"] == "normal" else None
    meta = {k: sel[k] for k in ("model", "effort") if sel[k]}
    r = _agy_once(runner, binp, sel, cwd, prompt, timeout, agent)
    blob = (r["err"] + r["out"]).lower()
    if agent and r["rc"] not in (0, None) and "agent" in blob and ("not found" in blob or "available agents" in blob):
        # custom agent not picked up by this agy build: fall back to the default agent (persona stays in the prompt)
        r = _agy_once(runner, binp, sel, cwd, prompt, timeout, None)
        meta["note"] = "default agent"
    env = last_json(r["out"])
    if isinstance(env, dict):
        text = (env.get("response") or "").strip()
        status = str(env.get("status", ""))
        if r["rc"] == 0 and status.upper() == "SUCCESS" and text and not env.get("finished_reason"):
            return {"ok": True, "text": text, "meta": meta}
        detail = env.get("error") or env.get("finished_reason") or tail(r["err"]) or f"status {status}"
        if text:
            detail = f"{detail}\n(partial reply: {text[:300]})"
    else:
        detail = tail(r["err"] or r["out"]) or f"agy exited with code {r['rc']}"
    if "authentication required" in (str(detail) + r["err"]).lower():
        detail = f"{detail}\n→ Sign in once:  cd {WORK_DIR} && agy   (sign in with your Google AI Pro account)"
    return {"ok": False, "error": str(detail), "timed_out": r["timed_out"], "meta": meta}


def run_claude(runner, binp, sel, cwd, rules, convo, timeout):
    web_tools = "WebSearch,WebFetch"
    cmd = [binp, "-p", "--output-format", "json", "--strict-mcp-config", "--no-session-persistence"]
    if sel["mode"] == "normal":
        # replace Claude Code's coding-agent system prompt entirely; only web tools (or none)
        system = f"{NORMAL_BASE['claude']}\n{NORMAL_COMMON}\n{WEB_ON if sel['web'] else WEB_OFF}\n\n{rules}"
        cmd += ["--system-prompt", system, "--tools", web_tools if sel["web"] else ""]
    else:
        # keep Claude Code as shipped; anything that would ask for permission is refused (reads in the folder still work)
        cmd += ["--append-system-prompt", rules, "--permission-mode", "dontAsk"]
    if sel["web"]:
        cmd += ["--allowedTools", web_tools]
    if sel["model"]:
        cmd += ["--model", sel["model"]]
    if sel["effort"]:
        cmd += ["--effort", sel["effort"]]
    r = runner.call("claude", cmd, convo, timeout, cwd)
    env = last_json(r["out"])
    meta = {"effort": sel["effort"]} if sel["effort"] else {}
    if isinstance(env, dict):
        text = (env.get("result") or "").strip()
        models = list((env.get("modelUsage") or {}).keys())
        if models:
            meta["model"] = models[0]
        elif sel["model"]:
            meta["model"] = sel["model"]
        if not env.get("is_error") and text:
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

def render_history(messages, user_name, budget):
    blocks = []
    used = 0
    for m in reversed(messages):
        if m["kind"] != "msg":
            continue
        who = user_name if m["role"] == "user" else AGENT_META[m["role"]]["name"]
        block = f"[{who}]\n{m['text'].strip()}"
        if used + len(block) > budget and blocks:
            blocks.append("[… earlier messages omitted …]")
            break
        if used + len(block) > budget:
            block = block[: max(200, budget)] + " …"
        blocks.append(block)
        used += len(block) + 2
    return "\n\n".join(reversed(blocks))


def build_prompt(aid, cfg, panel, history, kind, cwd=None):
    me = AGENT_META[aid]["name"]
    user = cfg["user_name"] or "the user"
    active = [f"{AGENT_META[a]['name']} ({AGENT_META[a]['company']})" for a in panel["order"] if panel["agents"][a]["enabled"]]
    if panel["agents"][aid]["mode"] == "cli":
        where = f"the folder {cwd}" if panel.get("workdir") else "an empty working folder"
        tool_rule = (f"- You are running as a command-line agent with read-only access to {where}. When it helps answer, "
                     "you may inspect files there with your tools, but never modify anything.")
    else:
        tool_rule = "- This is a conversation, not a coding task: do not run commands or touch files."
    system = (
        f"You are {me}, one of the AI assistants in a live group chat.\n"
        f"Participants: {user} (the human who owns this chat) and these AI assistants: {', '.join(active)}.\n"
        "Rules:\n"
        f"- Write only your own next message as {me}. Never write lines for anyone else and don't start with your name.\n"
        "- Talk naturally, like a group chat. Agree, disagree, correct, or build on what the others said and mention them by name "
        "when you do. Don't repeat points someone already made.\n"
        f"- {STYLES.get(cfg['style'], STYLES['concise'])}\n"
        f"{tool_rule}\n"
        "- If you genuinely have nothing to add, reply with exactly: PASS"
    )
    transcript = render_history(history, user, int(cfg.get("history_chars") or 16000))
    if kind == "discuss":
        instr = (f"{user} asked the assistants to keep discussing among themselves. As {me}, respond to the other "
                 "assistants' latest points: push back where you disagree, add what's missing, or reply PASS.")
    else:
        instr = f"Write {me}'s reply to {user}'s latest message."
    convo = f"Group chat so far (oldest first):\n\n{transcript}\n\n---\n{instr}"
    return system, convo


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
        for d in (APP_DIR, CHATS_DIR, WORK_DIR, TMP_DIR):
            d.mkdir(parents=True, exist_ok=True)
        write_support_files()
        self.cfg = load_config()
        self.runner = Runner()
        self.state_lock = threading.Lock()
        self.busy = False
        self.typing = []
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

    # -- conversation turns
    def start_turn(self, text, kind):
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
            if kind == "discuss" and not any(m["role"] in AGENT_IDS and m["kind"] == "msg" for m in self.chat.messages):
                return False, "Nothing to discuss yet. Send a message first."
            self.busy = True
            self.runner.cancel.clear()
            if kind == "reply":
                self.chat.add("user", text.strip())
            chat = self.chat
        threading.Thread(target=self._round, args=(chat, responders, kind), daemon=True).start()
        return True, ""

    def _one(self, chat, aid, history, kind):
        with self.state_lock:
            if aid not in self.typing:
                self.typing.append(aid)
            panel = copy.deepcopy(chat.panel)
        cfg = self.cfg
        binp = resolve_bin(aid, cfg)
        t0 = time.time()
        sel = panel["agents"][aid]
        cwd = WORK_DIR
        folder_err = ""
        if sel["mode"] == "cli" and panel.get("workdir"):
            cwd = Path(os.path.expanduser(panel["workdir"]))
            if not cwd.is_dir():
                folder_err = f"Folder for CLI mode not found: {cwd}"
        if not binp:
            res = {"ok": False, "error": f"`{AGENT_META[aid]['cli']}` not found on PATH. Install it or set its path in Settings.", "meta": {}}
        elif folder_err:
            res = {"ok": False, "error": folder_err, "meta": {}}
        else:
            rules, convo = build_prompt(aid, cfg, panel, history, kind, cwd)
            res = RUNNERS[aid](self.runner, binp, sel, cwd, rules, convo, int(cfg.get("timeout_sec") or 300))
        secs = round(time.time() - t0, 1)
        with self.state_lock:
            if aid in self.typing:
                self.typing.remove(aid)
            meta = dict(res.get("meta") or {}, secs=secs, mode=sel["mode"])
            if self.runner.cancel.is_set() and not res.get("ok"):
                return
            if res.get("ok"):
                txt = res["text"]
                if txt.strip().strip(".").upper() == "PASS":
                    chat.add(aid, "", kind="pass", meta=meta)
                else:
                    chat.add(aid, txt, meta=meta)
            else:
                err = res.get("error") or "Unknown error"
                if res.get("timed_out"):
                    err = f"Timed out after {cfg.get('timeout_sec')} s.\n{err}"
                chat.add(aid, err, kind="error", meta=meta)

    def _round(self, chat, responders, kind):
        try:
            if self.cfg.get("mode") == "parallel":
                snapshot = list(chat.messages)
                threads = [threading.Thread(target=self._one, args=(chat, a, snapshot, kind), daemon=True) for a in responders]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()
            else:
                for a in responders:
                    if self.runner.cancel.is_set():
                        break
                    self._one(chat, a, list(chat.messages), kind)
        finally:
            with self.state_lock:
                if self.runner.cancel.is_set():
                    chat.add("system", "Stopped.", kind="system")
                self.typing = []
                self.busy = False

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
            self.chat.panel = clean_panel(p)
            self.chat.save()
            return self.chat.panel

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
            return {"chat_id": c.id, "title": c.title, "seq": c.seq, "messages": msgs,
                    "busy": self.busy, "typing": list(self.typing), "panel": c.panel}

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
            if m["kind"] == "system":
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
                "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src 'self' data:"})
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
        if u.path == "/api/models":
            if not APP.models and not APP.models_busy:
                APP.refresh_models()
            return self._send(200, {"models": APP.models, "busy": APP.models_busy})
        if u.path == "/api/chats":
            return self._send(200, {"chats": list_chats(), "current": APP.chat.id})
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
        body = self._body()
        if body is None:
            return self._send(400, {"error": "bad request body"})
        if u.path == "/api/send":
            text = str(body.get("text") or "").strip()
            if not text:
                return self._send(400, {"error": "Empty message."})
            ok, err = APP.start_turn(text, "reply")
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/discuss":
            ok, err = APP.start_turn("", "discuss")
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/stop":
            APP.stop()
            return self._send(200, {"ok": True})
        if u.path == "/api/panel":
            return self._send(200, {"panel": APP.update_panel(body)})
        if u.path == "/api/config":
            try:
                APP.update_cfg(body)
            except (TypeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            return self._send(200, APP.public_cfg())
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
.who{font-size:12px;font-weight:650;margin-bottom:2px;display:flex;gap:8px;align-items:baseline;flex-wrap:wrap;padding-right:34px}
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
.copy{position:absolute;top:6px;right:8px;border:0;background:transparent;color:var(--muted);font-size:12px;opacity:0;padding:2px 4px}
.bubble:hover .copy,.bubble:focus-within .copy{opacity:1}
@media (hover:none){.copy{opacity:.6}}
.typing{display:flex;gap:10px;flex-wrap:wrap;margin:6px 0 2px;min-height:22px}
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
.badge{font-size:10.5px;font-weight:700;letter-spacing:.03em;border:1px solid currentColor;border-radius:5px;padding:0 4px;margin-left:2px}
.chip .st{width:7px;height:7px;border-radius:50%;background:var(--muted);flex:none}
.chip .st.ok{background:var(--ok)} .chip .st.bad{background:var(--err)}
.composer{display:flex;gap:8px;align-items:flex-end}
textarea{flex:1;resize:none;border:1px solid var(--line);border-radius:14px;padding:10px 12px;font:inherit;background:var(--bg);color:var(--ink);max-height:40vh;min-height:44px;outline:none}
textarea:focus{border-color:var(--accent)}
.send{border:0;background:var(--accent);color:var(--bg);border-radius:12px;padding:0 16px;height:44px;font-weight:650}
.actions{display:flex;gap:8px;align-items:center;margin-top:6px}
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
  <button class="iconbtn" id="newBtn" title="New thread with the same lineup">New</button>
  <button class="iconbtn" id="setBtn" title="Settings">Settings</button>
</header>
<main id="main"><div class="wrap" id="list"></div><div class="wrap"><div class="typing" id="typing"></div></div></main>
<footer>
  <div class="wrap">
    <div class="lineup" id="lineup" aria-label="This thread's lineup"></div>
    <div class="composer">
      <textarea id="input" rows="1" placeholder="Message the group…"></textarea>
      <button class="send" id="sendBtn">Send</button>
    </div>
    <div class="actions">
      <button class="ghost" id="discussBtn" title="Let the AIs answer each other for one more round">Keep discussing</button>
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
  return b.join(" · ");
}
function addMsg(m){
  const list = $("list");
  const empty = list.querySelector(".empty"); if (empty) empty.remove();
  if (m.kind === "system"){ const d=document.createElement("div"); d.className="note"; d.textContent=m.text; list.appendChild(d); return; }
  if (m.kind === "pass"){ const d=document.createElement("div"); d.className="note"; d.textContent=(NAMES[m.role]||m.role)+" had nothing to add."; list.appendChild(d); return; }
  const row = document.createElement("div"); const isUser = m.role === "user";
  row.className = "row " + (isUser ? "user" : "ai");
  const b = document.createElement("div"); b.className = "bubble" + (m.kind === "error" ? " error" : "");
  if (!isUser){
    const av = document.createElement("div"); av.className = "av " + m.role; av.textContent = INIT[m.role] || "?"; row.appendChild(av);
    const who = document.createElement("div"); who.className = "who " + m.role;
    who.innerHTML = esc(NAMES[m.role] || m.role) + (m.meta && m.meta.mode === "cli" ? ' <span class="badge" title="CLI agent mode">CLI</span>' : "") + (m.kind==="error" ? " · couldn't reply" : "") + ' <span class="m">'+esc(fmtMeta(m.meta))+'</span>';
    b.appendChild(who);
  }
  const body = document.createElement("div"); body.className = "body";
  if (m.kind === "error") body.textContent = m.text; else body.innerHTML = md(m.text);
  b.appendChild(body);
  if (m.kind !== "error"){
    const c = document.createElement("button"); c.className = "copy"; c.textContent = "copy"; c.title = "Copy message";
    c.onclick = async ()=>{ try{ await navigator.clipboard.writeText(m.text); toast("Copied"); }catch(e){ toast("Copy failed"); } };
    b.appendChild(c);
  }
  row.appendChild(b); list.appendChild(row);
}
function showEmpty(){
  $("list").innerHTML = '<div class="empty"><h2>New thread</h2><p>Choose who is in this thread and which model each one uses: tap a name above the message box. <b>Normal</b> makes them chat assistants like the web and desktop apps. <b>CLI</b> runs them as coding agents that can read a folder you pick.</p><p>Each AI replies in turn and reads what the others said. Use <code>@gpt</code>, <code>@gemini</code> or <code>@claude</code> to ask one directly. <b>Keep discussing</b> lets them answer each other.</p></div>';
}
function setTyping(arr){
  $("typing").innerHTML = (arr||[]).map(a => '<span class="tchip '+a+'"><b>'+esc(NAMES[a])+'</b> is typing <span class="dots"><span></span><span></span><span></span></span></span>').join("");
}
function nearBottom(){ const el=$("main"); return el.scrollHeight - el.scrollTop - el.clientHeight < 160; }
function toBottom(){ const el=$("main"); el.scrollTop = el.scrollHeight; }
function setBusy(b){
  busy = b;
  $("stopBtn").style.display = b ? "" : "none";
  $("discussBtn").disabled = b; $("sendBtn").disabled = b; $("newBtn").disabled = b;
}

async function poll(){
  if (polling) return; polling = true; clearTimeout(pollTimer);
  try{
    const s = await api("GET", "/api/state?since=" + since);
    if (s.chat_id !== chatId){ chatId = s.chat_id; since = 0; $("list").innerHTML = ""; polling = false; return poll(); }
    const stick = nearBottom();
    if (since === 0 && !s.messages.length) showEmpty();
    for (const m of s.messages) addMsg(m);
    since = s.seq;
    $("title").firstChild.nodeValue = s.title || "AI Group Chat";
    if (JSON.stringify(s.panel) !== JSON.stringify(PANEL)){ PANEL = s.panel; renderLineup(); if (pickAid) renderPicker(); }
    setTyping(s.typing); setBusy(s.busy);
    if (stick || s.messages.length) toBottom();
    pollTimer = setTimeout(()=>{ polling=false; poll(); }, s.busy ? 700 : 2500);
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
async function send(){
  const ta = $("input"); const text = ta.value.trim();
  if (!text || busy) return;
  try{ await api("POST", "/api/send", {text}); ta.value = ""; autosize(); kick(); }
  catch(e){ if (e.message!=="auth") toast(e.message); }
}
async function discuss(){
  try{ await api("POST", "/api/discuss", {}); kick(); }catch(e){ if (e.message!=="auth") toast(e.message); }
}
function autosize(){ const ta=$("input"); ta.style.height="auto"; ta.style.height=Math.min(ta.scrollHeight, innerHeight*0.4)+"px"; }

/* ---------- settings ---------- */
function openSheet(){ $("sheetRoot").classList.add("open"); renderSettings(); loadChats(); }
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
  try{ CFG = await api("POST", "/api/config", patch); renderSettings(); renderLineup(); }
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
  $("sendBtn").onclick = send; $("discussBtn").onclick = discuss;
  $("stopBtn").onclick = async ()=>{ try{ await api("POST","/api/stop",{}); kick(); }catch(e){} };
  $("setBtn").onclick = openSheet; $("closeSet").onclick = closeSheet; $("scrim").onclick = closeSheet;
  $("newBtn").onclick = newChat; $("newBtn2").onclick = newChat;
  $("healthBtn").onclick = ()=>{ CFG.health_busy = true; renderSettings(); checkHealth(); };
  $("userName").onchange = e=>saveCfg({user_name:e.target.value});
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
  document.addEventListener("keydown", e=>{ if (e.key === "Escape"){ closePicker(); closeSheet(); } });
  const ta = $("input");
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
