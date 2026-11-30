"""Test isolation helpers, fake CLI executables, and fake RUNNERS harness."""

import fcntl
import json
import os
import stat
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def load_isolated_groupchat(tmp_root):
    """Load `groupchat` (and any `aigc` submodules) bound to isolated temp dirs."""
    root = Path(tmp_root)
    data_dir = root / "data"
    home_dir = root / "home"
    data_dir.mkdir(parents=True, exist_ok=True)
    (home_dir / ".local" / "bin").mkdir(parents=True, exist_ok=True)

    os.environ["AI_GROUPCHAT_HOME"] = str(data_dir)
    os.environ["HOME"] = str(home_dir)

    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))

    for name in list(sys.modules):
        if name == "groupchat" or name == "aigc" or name.startswith("aigc."):
            sys.modules.pop(name, None)

    import groupchat
    return groupchat


@contextmanager
def isolated_env(tmp_root):
    """Context manager isolating AI_GROUPCHAT_HOME and HOME around `groupchat`."""
    old_app_home = os.environ.get("AI_GROUPCHAT_HOME")
    old_home = os.environ.get("HOME")
    try:
        yield load_isolated_groupchat(tmp_root)
    finally:
        if old_app_home is None:
            os.environ.pop("AI_GROUPCHAT_HOME", None)
        else:
            os.environ["AI_GROUPCHAT_HOME"] = old_app_home
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home
        for name in list(sys.modules):
            if name == "groupchat" or name == "aigc" or name.startswith("aigc."):
                sys.modules.pop(name, None)


_FAKE_CLI_SCRIPT = r'''#!/usr/bin/env python3
import fcntl
import json
import os
import sys
import tempfile
import time
from pathlib import Path

BIN_NAME = Path(sys.argv[0]).name
AID = {"codex": "gpt", "codex-termux": "gpt", "agy": "gemini", "claude": "claude"}[BIN_NAME]
DIR = Path(__file__).resolve().parent
SCENARIO_FILE = DIR / f"scenario-{AID}.json"
LOCK_FILE = DIR / f"scenario-{AID}.lock"
CALLS_FILE = DIR / "calls.jsonl"


def next_scenario():
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            if not SCENARIO_FILE.exists():
                return {"mode": "ok", "text": f"Default fake reply from {AID}."}
            entry = json.loads(SCENARIO_FILE.read_text(encoding="utf-8"))
            if isinstance(entry, list):
                if not entry:
                    return {"mode": "ok", "text": f"Default fake reply from {AID}."}
                item = entry.pop(0)
                fd, tmp = tempfile.mkstemp(dir=str(DIR), prefix=f".tmp-sc-{AID}-", suffix=".json")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as tf:
                        json.dump(entry, tf, indent=2)
                        tf.flush()
                    os.replace(tmp, SCENARIO_FILE)
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
                return item
            if isinstance(entry, dict):
                return entry
            return {"mode": "ok", "text": f"Default fake reply from {AID}."}
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def log_call(argv, stdin_data):
    rec = {
        "aid": AID,
        "bin": BIN_NAME,
        "argv": argv,
        "stdin": stdin_data,
        "cwd": os.getcwd(),
    }
    with open(CALLS_FILE, "a", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def arg_value(argv, flag):
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
    return None


def main():
    argv = sys.argv[1:]

    # Health & model catalog commands
    if argv == ["--version"]:
        print(f"{BIN_NAME} 1.0.0-fake", flush=True)
        return 0
    if AID == "gpt" and argv == ["login", "status"]:
        print("Logged in using ChatGPT", flush=True)
        return 0
    if AID == "gpt" and argv == ["debug", "models"]:
        print(json.dumps({
            "models": [
                {
                    "slug": "gpt-5.4",
                    "display_name": "GPT-5.4",
                    "description": "Fake Codex model",
                    "visibility": "list",
                    "priority": 1,
                    "default_reasoning_level": "medium",
                    "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}],
                }
            ]
        }), flush=True)
        return 0
    if AID == "gemini" and argv[:2] == ["models", "--output-format"]:
        print(json.dumps({"models": [{"id": "gemini-3-pro", "label": "Gemini 3 Pro"}]}), flush=True)
        return 0
    if AID == "claude" and argv == ["auth", "status", "--json"]:
        print(json.dumps({"loggedIn": True, "authMethod": "claude.ai", "subscriptionType": "max"}), flush=True)
        return 0

    stdin_data = ""
    if AID in ("gpt", "claude") and not sys.stdin.isatty():
        stdin_data = sys.stdin.read()
    log_call(argv, stdin_data)

    sc = next_scenario()
    mode = sc.get("mode", "ok")
    text = sc.get("text", f"Fake {AID} reply")
    chunks = sc.get("chunks") or [text]
    delay = float(sc.get("delay_sec") or 0.0)
    last_path = arg_value(argv, "-o") if AID == "gpt" else None
    requested_agent = arg_value(argv, "--agent") if AID == "gemini" else None

    if mode == "timeout":
        if sc.get("partial"):
            emit_partial(sc["partial"], requested_agent)
        time.sleep(float(sc.get("sleep_sec") or 10.0))
        return 0

    if mode == "stream_then_wait":
        emit_partial(sc.get("partial") or "Partial reply...", requested_agent)
        ready = sc.get("ready_file")
        if ready:
            Path(ready).write_text("ready", encoding="utf-8")
        time.sleep(float(sc.get("sleep_sec") or 10.0))
        return 0

    if mode == "malformed_only":
        print("NOT JSON AT ALL", flush=True)
        print('{"type": "item.completed", "broken": ', flush=True)
        return int(sc.get("rc") or 0)

    if mode == "nonzero":
        sys.stderr.write(sc.get("stderr") or f"ERROR: {AID} failed\n")
        sys.stderr.flush()
        return int(sc.get("rc") or 2)

    if mode == "auth_error":
        if AID == "gpt":
            sys.stderr.write("ERROR: 401 Unauthorized - Not logged in\n")
            sys.stderr.flush()
            return 1
        if AID == "gemini":
            print(json.dumps({"event": "init", "init": {"agent": requested_agent or "groupchat-normal"}}), flush=True)
            print(json.dumps({"event": "result", "result": {"status": "ERROR", "error": "authentication required"}}), flush=True)
            return 1
        print(json.dumps({"type": "result", "is_error": True, "result": "Not logged in. Please run /login"}), flush=True)
        return 1

    if mode == "gemini_wrong_agent":
        print(json.dumps({"event": "init", "init": {"agent": sc.get("actual_agent") or "default-unrestricted"}}), flush=True)
        time.sleep(float(sc.get("sleep_sec") or 2.0))
        return 0

    if mode == "gemini_disallowed_tool":
        print(json.dumps({"event": "init", "init": {"agent": requested_agent or "groupchat-normal"}}), flush=True)
        print(json.dumps({"event": "step_update", "step_update": {"tool_name": sc.get("tool") or "write_to_file"}}), flush=True)
        time.sleep(float(sc.get("sleep_sec") or 2.0))
        return 0

    # ok / pass / malformed_mixed
    if mode == "pass":
        text = sc.get("text") or "PASS"
        chunks = [text]

    if mode == "malformed_mixed":
        print("plain non-json log line", flush=True)
        print('{"truncated": ', flush=True)

    if AID == "gpt":
        print(json.dumps({"type": "item.started", "item": {"type": "reasoning"}}), flush=True)
        if delay:
            time.sleep(delay)
        if mode == "malformed_mixed":
            print("another non-json line", flush=True)
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text}}), flush=True)
        if last_path and not sc.get("skip_last_path"):
            Path(last_path).write_text(text, encoding="utf-8")
        return 0

    if AID == "gemini":
        print(json.dumps({"event": "init", "init": {"agent": requested_agent or "groupchat-normal"}}), flush=True)
        if sc.get("allowed_tool"):
            print(json.dumps({"event": "step_update", "step_update": {"tool_name": sc["allowed_tool"]}}), flush=True)
        for c in chunks:
            if delay:
                time.sleep(delay)
            print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": c}}), flush=True)
        print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": text}}), flush=True)
        return 0

    # claude
    print(json.dumps({
        "type": "stream_event",
        "event": {"type": "content_block_start", "content_block": {"type": "tool_use", "name": "Read"}},
    }), flush=True)
    for c in chunks:
        if delay:
            time.sleep(delay)
        print(json.dumps({
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": c}},
        }), flush=True)
    model_used = sc.get("model_used") or arg_value(argv, "--model") or "claude-sonnet-5-5"
    print(json.dumps({
        "type": "result",
        "is_error": False,
        "result": text,
        "modelUsage": {model_used: {"inputTokens": 12, "outputTokens": 24}},
    }), flush=True)
    return 0


def emit_partial(partial, requested_agent):
    if AID == "gpt":
        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": partial}}), flush=True)
    elif AID == "gemini":
        print(json.dumps({"event": "init", "init": {"agent": requested_agent or "groupchat-normal"}}), flush=True)
        print(json.dumps({"event": "step_update", "step_update": {"step_type": "agent_response", "text_delta": partial}}), flush=True)
    else:
        print(json.dumps({
            "type": "stream_event",
            "event": {"type": "content_block_delta", "delta": {"type": "text_delta", "text": partial}},
        }), flush=True)


if __name__ == "__main__":
    sys.exit(main())
'''


class FakeCLISuite:
    """Writes fake codex/codex-termux/agy/claude scripts to a temp dir and manages scenarios."""

    def __init__(self, root_dir):
        self.bin_dir = Path(root_dir) / "fakebin"
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        self.calls_path = self.bin_dir / "calls.jsonl"
        self.scenarios = {}
        self._lock = threading.Lock()

        for name in ("codex", "codex-termux", "agy", "claude"):
            p = self.bin_dir / name
            # Use this interpreter's absolute path: Termux has no /usr/bin/env.
            script = _FAKE_CLI_SCRIPT.replace("#!/usr/bin/env python3", f"#!{sys.executable}", 1)
            p.write_text(script, encoding="utf-8")
            p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        wake = self.bin_dir / "termux-wake-lock"
        wake.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        wake.chmod(wake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def _scenario_path(self, aid):
        return self.bin_dir / f"scenario-{aid}.json"

    def _lock_path(self, aid):
        return self.bin_dir / f"scenario-{aid}.lock"

    def _flush_aid(self, aid):
        sc_path = self._scenario_path(aid)
        lock_path = self._lock_path(aid)
        payload = self.scenarios.get(aid)
        with open(lock_path, "a+", encoding="utf-8") as lf:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            try:
                if payload is None:
                    if sc_path.exists():
                        sc_path.unlink()
                    return
                fd, tmp = tempfile.mkstemp(dir=str(self.bin_dir), prefix=f".tmp-sc-{aid}-", suffix=".json")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as tf:
                        json.dump(payload, tf, indent=2)
                        tf.flush()
                    os.replace(tmp, sc_path)
                except Exception:
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    raise
            finally:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)

    def bins_cfg(self):
        return {
            "gpt": str(self.bin_dir / "codex"),
            "gemini": str(self.bin_dir / "agy"),
            "claude": str(self.bin_dir / "claude"),
        }

    def set_scenario(self, aid, scenario):
        with self._lock:
            self.scenarios[aid] = scenario
            self._flush_aid(aid)

    def set_queue(self, aid, scenarios):
        with self._lock:
            self.scenarios[aid] = list(scenarios)
            self._flush_aid(aid)

    def clear_calls(self):
        if self.calls_path.exists():
            self.calls_path.unlink()

    def read_calls(self):
        if not self.calls_path.exists():
            return []
        rows = []
        for line in self.calls_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
        return rows


class FakeRunners:
    """In-process fake RUNNERS harness with deterministic synchronization hooks."""

    def __init__(self):
        self.lock = threading.Lock()
        self.calls = []
        self.handlers = {}

    def set_reply(self, aid, text, meta=None):
        def fn(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            draft.replace(text) if aid == "gpt" else draft.append(text)
            return {"ok": True, "text": text, "meta": dict(meta or {})}
        with self.lock:
            self.handlers[aid] = fn

    def set_sequence(self, aid, outcomes):
        items = list(outcomes)

        def fn(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            with self.lock:
                if not items:
                    return {"ok": False, "error": f"FakeRunners sequence exhausted for {aid}", "meta": {}}
                head = items.pop(0) if len(items) > 1 else items[0]
            if callable(head):
                return head(runner, binp, sel, cwd, rules, convo, timeout, draft, att)
            res = dict(head)
            if res.get("ok") and res.get("text"):
                draft.append(res["text"])
            return res

        with self.lock:
            self.handlers[aid] = fn

    def set_blocking(self, aid, partial, started_evt, release_evt, final_text="Done"):
        def fn(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            if partial:
                draft.append(partial)
            started_evt.set()
            while not release_evt.is_set() and not runner.cancel.is_set():
                time.sleep(0.01)
            if runner.cancel.is_set():
                return {"ok": False, "error": "cancelled", "timed_out": False, "meta": {}}
            draft.append(final_text)
            return {"ok": True, "text": final_text, "meta": {}}

        with self.lock:
            self.handlers[aid] = fn

    def _run(self, aid):
        def runner_fn(runner, binp, sel, cwd, rules, convo, timeout, draft, att):
            with self.lock:
                self.calls.append({
                    "aid": aid,
                    "binp": binp,
                    "sel": dict(sel),
                    "cwd": str(cwd),
                    "rules": rules,
                    "convo": convo,
                    "timeout": timeout,
                    "att": dict(att),
                })
                fn = self.handlers.get(aid)
            if fn:
                return fn(runner, binp, sel, cwd, rules, convo, timeout, draft, att)
            text = f"Fake {aid} response"
            draft.append(text)
            return {"ok": True, "text": text, "meta": {}}

        return runner_fn

    def as_dict(self):
        return {aid: self._run(aid) for aid in ("gpt", "gemini", "claude")}

    @contextmanager
    def patched(self, gc_mod):
        orig = dict(gc_mod.RUNNERS)
        targets = [gc_mod.RUNNERS]
        # Also patch split module RUNNERS if Phase 2+ is active
        try:
            import aigc.adapters.catalog as cat
            if cat.RUNNERS is not gc_mod.RUNNERS:
                targets.append(cat.RUNNERS)
        except ImportError:
            pass
        new_map = self.as_dict()
        for t in targets:
            t.update(new_map)
        try:
            yield self
        finally:
            for t in targets:
                t.clear()
                t.update(orig)
