"""CLI process execution, cancellation, stream parsing, and support files."""

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from aigc import config


def write_support_files():
    """Codex normal-mode base instructions and the two read-only Antigravity agents."""
    pdir = config.APP_DIR / "prompts"
    pdir.mkdir(parents=True, exist_ok=True)
    for web, line in (("web", config.WEB_ON), ("noweb", config.WEB_OFF)):
        (pdir / f"gpt-normal-{web}.md").write_text(
            f"{config.NORMAL_BASE['gpt']}\n{config.NORMAL_COMMON}\n{line}\n", encoding="utf-8"
        )
    bodies = {
        "normal": f"{config.NORMAL_BASE['gemini']}\n{config.NORMAL_COMMON}\n{config.WEB_ON}\n",
        "cli": ("You are Gemini, an AI coding assistant made by Google, taking part in a group chat. You can inspect the "
                "user's folder read-only (read_file, view_file, list_dir, grep_search, find_by_name) and search the web. You cannot "
                "change files or run commands.\n"),
    }
    for mode, (name, tools) in config.GEMINI_AGENTS.items():
        adir = config.AGY_AGENTS_DIR / name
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
    old = config.WORK_DIR / ".agents" / "agents" / "groupchat-normal"      # v1.2 put an unrestricted copy here
    if (old / "agent.md").exists():
        (old / "agent.md").unlink()
        for d in (old, old.parent, old.parent.parent):
            try:
                d.rmdir()
            except OSError:
                break


def gpt_instructions_file(web: bool) -> str:
    return str(config.APP_DIR / "prompts" / f"gpt-normal-{'web' if web else 'noweb'}.md")


def resolve_bin(aid: str, cfg: dict):
    custom = (cfg.get("bins", {}).get(aid) or "").strip()
    if custom:
        p = os.path.expanduser(custom)
        return p if (os.path.isfile(p) or shutil.which(p)) else None
    name = config.AGENT_META[aid]["cli"]
    if aid == "gpt":
        # Termux: prefer the codex-termux wrapper (starts its proxy, sets SSL_CERT_FILE, runs the right binary)
        wrap = shutil.which("codex-termux") or str(Path.home() / ".local" / "bin" / "codex-termux")
        if os.path.isfile(wrap):
            return wrap
    found = shutil.which(name)
    if not found:
        cand = Path.home() / ".local" / "bin" / (name + (".exe" if config.IS_WIN else ""))
        if cand.exists():
            found = str(cand)
    return found


_SECRET_ENV_SUFFIXES = ("_API_KEY", "_AUTH_TOKEN", "_ACCESS_TOKEN")


def child_env(aid: str, extra_env=None) -> dict:
    env = os.environ.copy()
    # A provider should not inherit other providers' billing credentials or generic API tokens.
    for keys in config.API_KEY_ENV.values():
        for k in keys:
            env.pop(k, None)
    for key in list(env):
        if key.upper().endswith(_SECRET_ENV_SUFFIXES):
            env.pop(key, None)
    if extra_env:
        for k, v in extra_env.items():
            if v is None:
                env.pop(k, None)
            else:
                env[str(k)] = str(v)
    env["NO_COLOR"] = "1"
    env["AIGC_IN_TURN"] = "1"      # `aigc-room ask` refuses here: this AI's own turn is what it would wait for
    local_bin = str(Path.home() / ".local" / "bin")
    if local_bin not in env.get("PATH", "").split(os.pathsep):
        env["PATH"] = env.get("PATH", "") + os.pathsep + local_bin
    return env


def quick_run(aid, args, timeout=45):
    """Short helper for status / version / model-list commands."""
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                          env=child_env(aid), cwd=str(config.WORK_DIR), encoding="utf-8", errors="replace")


def kill_tree(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if config.IS_WIN:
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
        self.proc_meta = {}
        self.lock = threading.Lock()
        self.cancel = threading.Event()

    def call(self, aid, cmd, stdin_text, timeout, cwd, on_line=None, *, activity=None):
        kw = dict(stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=str(cwd), env=child_env(aid),
                  text=True, encoding="utf-8", errors="replace", bufsize=1)
        if config.IS_WIN:
            kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            kw["start_new_session"] = True
        # Serialize launch and registration with Stop. Each invocation has its own PID.
        with self.lock:
            if self.cancel.is_set():
                return {"rc": None, "out": "", "err": "", "timed_out": False, "aborted": "cancelled"}
            try:
                proc = subprocess.Popen(cmd, **kw)
            except OSError as e:
                return {"rc": None, "out": "", "err": f"Could not start {cmd[0]}: {e}", "timed_out": False, "aborted": ""}
            skipped = threading.Event()
            self.procs[proc.pid] = proc
            self.proc_meta[proc.pid] = {"aid": aid, "skipped": skipped}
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
        tf = None
        if stdin_text is not None:
            tf = threading.Thread(target=feed, daemon=True)
            tf.start()
        finished = threading.Event()
        deadline = time.monotonic() + timeout
        if activity:
            activity.touch()

        def watchdog():
            while not finished.is_set():
                limit = min(deadline, activity.expires) if activity else deadline
                remaining = limit - time.monotonic()
                if remaining > 0:
                    finished.wait(remaining)
                    continue
                if activity and limit != min(deadline, activity.expires):
                    continue  # progress raced the wakeup
                if proc.poll() is None and not finished.is_set():
                    if activity:
                        activity.reason = "idle" if limit < deadline else "absolute"
                    timed_out.set()
                    kill_tree(proc)
                return

        threading.Thread(target=watchdog, daemon=True).start()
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
            finished.set()
            if tf is not None:
                tf.join(timeout=1)
            te.join(timeout=5)
            for pipe, still_reading in (
                (proc.stdin, tf is not None and tf.is_alive()),
                (proc.stdout, False),
                (proc.stderr, te.is_alive()),
            ):
                if pipe is not None and not still_reading:
                    try:
                        pipe.close()
                    except (OSError, ValueError):
                        pass
            with self.lock:
                self.procs.pop(proc.pid, None)
                self.proc_meta.pop(proc.pid, None)
        return {"rc": proc.returncode, "out": "".join(out_lines), "err": "".join(err_buf),
                "timed_out": timed_out.is_set(), "aborted": "cancelled" if self.cancel.is_set() else ("skipped" if skipped.is_set() and not aborted[0] else aborted[0])}

    def skip_current(self, aid=None):
        with self.lock:
            targets = []
            for pid, proc in list(self.procs.items()):
                meta = self.proc_meta.get(pid) or {}
                if aid and meta.get("aid") != aid:
                    continue
                ev = meta.get("skipped")
                if ev:
                    ev.set()
                targets.append(proc)
        for proc in targets:
            kill_tree(proc)
        return len(targets)

    def stop_all(self):
        self.cancel.set()
        with self.lock:
            procs = list(self.procs.values())
        for p in procs:
            kill_tree(p)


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
