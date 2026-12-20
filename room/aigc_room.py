#!/usr/bin/env python3
"""aigc-room: use AI Group Chat's shared Room from any shell on the device that runs the app.

Works from a terminal, from inside Claude Code / Codex / Antigravity, and through Desktop Commander.
Python 3.9+, standard library only. Run `aigc-room guide` for the rules, `aigc-room --help` for the options.
"""

import argparse
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
import shutil
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("AI_GROUPCHAT_HOME") or Path.home() / ".ai-groupchat")
PORTS = (8765, 8766)
AGENT_NAME = "room-voice"
AGENT_FILE = Path.home() / ".gemini" / "config" / "agents" / AGENT_NAME / "agent.md"
GUIDE = REPO / "room" / "skills" / "aigc-room" / "SKILL.md"
COMMAND_MARK = "@AIGC_ROOM@"           # replaced with this command's full path by install.sh
# With one of these set, agy signs in with a key: that bills the key, and voice mode isn't offered.
GEMINI_KEYS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_APPLICATION_CREDENTIALS")
OK, FAILED, USAGE, NO_SERVER, TIMED_OUT = 0, 1, 2, 3, 4


class Problem(Exception):
    def __init__(self, text, code=FAILED):
        super().__init__(text)
        self.code = code


def say(text=""):
    print(text, flush=True)            # flushed: Desktop Commander shows output while the command still runs


INSTALLED = Path.home() / ".local" / "bin" / "aigc-room"


def command_path() -> str:
    """How to run this command again, in full: an app's shell may not have ~/.local/bin on PATH, and agy's
    permission rule only matches the exact path."""
    return str(INSTALLED) if INSTALLED.is_file() else f"python3 {Path(__file__).resolve()}"


def read_json(path) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


class Server:
    """The running app on this device. The token is only sent to a server that proves it already knows it."""

    def __init__(self):
        self.cfg = read_json(DATA / "config.json")
        self.token = str(self.cfg.get("token") or "")
        if not self.token:
            raise Problem(f"No AI Group Chat data in {DATA}. Start the app once on this device first.", NO_SERVER)
        self.port = next((p for p in self._ports() if self._proves(p)), None)
        if not self.port:
            start = f"bash {REPO}/launch.sh --print" if "com.termux" in str(REPO) else f"python3 {REPO}/groupchat.py"
            raise Problem(f"AI Group Chat isn't running on this device. Start it with: {start}", NO_SERVER)

    @staticmethod
    def _ports():
        pinned = os.environ.get("AIGC_ROOM_PORT")
        found = [pinned] if pinned else [read_json(DATA / "server.json").get("port"), os.environ.get("GC_PORT"), *PORTS]
        out = []
        for raw in found:
            try:
                port = int(raw)
            except (TypeError, ValueError):
                continue
            if 0 < port < 65536 and port not in out:
                out.append(port)
        return out

    def _proves(self, port) -> bool:
        nonce = secrets.token_hex(32)
        want = hmac.new(self.token.encode(), ("AIGC-SERVER-v1:" + nonce).encode("ascii"), hashlib.sha256).hexdigest()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
        try:
            conn.request("GET", "/api/server-proof?nonce=" + nonce)
            resp = conn.getresponse()
            return resp.status == 200 and hmac.compare_digest(resp.read(65), want.encode("ascii"))
        except (OSError, http.client.HTTPException):
            return False
        finally:
            conn.close()

    def call(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            conn.request(method, path, body=data, headers={"X-Token": self.token, "Content-Type": "application/json"})
            resp = conn.getresponse()
            raw = resp.read()
        except (OSError, http.client.HTTPException) as e:
            raise Problem(f"Lost the connection to AI Group Chat: {e}", NO_SERVER)
        finally:
            conn.close()
        try:
            value = json.loads(raw.decode("utf-8"))
        except ValueError:
            value = {}
        if resp.status == 404 and value.get("error") == "not found":
            raise Problem("The running app is older than this command and has no Room. Restart it.", NO_SERVER)
        return resp.status, value

    def get(self, path):
        status, value = self.call("GET", path)
        if status != 200:
            raise Problem(value.get("error") or f"HTTP {status}")
        return value


# -- output ------------------------------------------------------------------------------------------------
def speaker(m) -> str:
    who = m["who"]
    if m.get("guest"):
        who += " (guest)"
    if m.get("via"):
        who += f" (via {m['via']}, to {', '.join(m.get('to_names') or [])})"
    return who


def body_of(m, limit=0) -> str:
    if m["kind"] == "pass":
        return "(had nothing to add)"
    text = ("Couldn't reply: " if m["kind"] == "error" else "") + (m.get("text") or "")
    if m.get("stopped"):
        text += "\n(stopped before it finished)"
    if limit and len(text) > limit:
        text = text[:limit].rstrip() + f"\n[... {len(text) - limit} more characters: {command_path()} read --only {m['seq']}]"
    return text


def show(m, limit=0):
    say(f"#{m['seq']} {speaker(m)}: {body_of(m, limit)}")


# -- commands ----------------------------------------------------------------------------------------------
def guest_name(args) -> str:
    name = args.name or os.environ.get("AIGC_ROOM_NAME") or ""
    if not name.strip():
        raise Problem("Say who you are, for example: --as Duet", USAGE)
    return name


def message(parts) -> str:
    text = sys.stdin.read() if parts == ["-"] else " ".join(parts)
    if not text.strip():
        raise Problem("The message is empty.", USAGE)
    return text


def follow(server, seq, deadline) -> int:
    """Print each reply to #seq as it arrives. Survives a short restart of the app."""
    shown, lost_at, pause = set(), None, 0.3
    while True:
        try:
            state = server.get(f"/api/room/answer?seq={seq}")
            lost_at = None
        except Problem as e:
            if e.code != NO_SERVER:
                raise
            lost_at = lost_at or time.monotonic()
            if time.monotonic() - lost_at > 20:
                raise
            time.sleep(1)
            continue
        for m in state["replies"]:
            if m["seq"] not in shown:
                shown.add(m["seq"])
                say()
                show(m)
        if state["done"]:
            if state["waiting"]:
                say(f"\nNo reply from {', '.join(state['waiting'])}: the turn was stopped or ended early.")
            good = [m for m in state["replies"] if m["kind"] != "error"]
            return OK if good and not state["waiting"] else FAILED
        if time.monotonic() >= deadline:
            say(f"\nStill waiting for {', '.join(state['waiting'])}. Collect it later with: {command_path()} wait {seq}")
            return TIMED_OUT
        time.sleep(pause)
        pause = min(1.5, pause * 1.3)


def cmd_ask(args) -> int:
    if os.environ.get("AIGC_IN_TURN"):
        raise Problem("You're answering inside AI Group Chat right now, so asking from here would wait for yourself. "
                      "Say in your reply who should look at it.", USAGE)
    name, text = guest_name(args), message(args.text)
    server = Server()
    deadline, told = time.monotonic() + args.timeout, False
    while True:
        status, value = server.call("POST", "/api/room/ask", {"from": name, "to": args.who, "text": text})
        if status == 200:
            break
        if not (status == 409 and value.get("busy")):
            raise Problem(value.get("error") or f"HTTP {status}")
        if args.no_wait or time.monotonic() >= deadline:
            raise Problem(f"Not sent: {value.get('error') or 'the app is busy.'} Try again in a moment.", TIMED_OUT)
        if not told:
            say("Someone is still replying. Yours goes next...")
            told = True
        time.sleep(1)
    seq, names = value["seq"], ", ".join(value["to_names"])
    if args.no_wait:
        say(f"Asked {names} (#{seq}). Get the reply with: {command_path()} wait {seq}")
        return OK
    say(f"Asked {names} (#{seq}). Waiting for the reply...")
    return follow(server, seq, deadline)


def cmd_wait(args) -> int:
    return follow(Server(), args.seq, time.monotonic() + args.timeout)


def cmd_log(args) -> int:
    status, value = Server().call("POST", "/api/room/log", {"from": guest_name(args), "text": message(args.text)})
    if status != 200:
        raise Problem(value.get("error") or f"HTTP {status}")
    say(f"Logged (#{value['seq']}).")
    return OK


def cmd_read(args) -> int:
    if args.only:
        view = Server().get(f"/api/room?since={max(0, args.only - 1)}")
        found = next((m for m in view["messages"] if m["seq"] == args.only), None)
        if not found:
            raise Problem(f"There's no message #{args.only} in the Room.")
        show(found)
        return OK
    last = args.last if args.last is not None else (0 if args.since else 10)
    view = Server().get(f"/api/room?since={max(0, args.since)}&last={max(0, last)}")
    if not view["messages"]:
        say("Nothing new in the Room." if args.since else "The Room is empty.")
    for m in view["messages"]:
        show(m, 0 if args.full else 1200)
    if view["exists"]:
        newest = view["messages"][-1]["seq"] if view["messages"] else view["seq"]
        say(f"\nNext time: {command_path()} read --since {newest}")
    return OK


def cmd_status(_args) -> int:
    view = Server().get("/api/room?last=1")
    if not view["exists"]:
        say("The Room hasn't been used yet. The first ask or log opens it, with Claude, GPT and Gemini in it.")
        return OK
    say(f"Can be asked: {', '.join(view['can_ask']) or 'nobody (turn someone on in the app)'}")
    if view["off"]:
        say(f"Switched off: {', '.join(view['off'])}")
    say(f"Guests so far: {', '.join(g['name'] for g in view['guests']) or 'none'}")
    if view["busy"]:
        say(f"Replying now: {', '.join(view['working']) or 'someone'}" + ("" if view["open"] else " (in another thread)"))
    else:
        say("Replying now: nobody")
    say(f"Messages: {view['total']}, newest #{view['seq']}")
    return OK


def cmd_stop(_args) -> int:
    status, value = Server().call("POST", "/api/room/stop", {})
    if status != 200:
        raise Problem(value.get("error") or f"HTTP {status}")
    say("Stopped." if value["stopped"] else "Nothing was running in the Room.")
    return OK


def cmd_open(_args) -> int:
    status, value = Server().call("POST", "/api/room/open", {})
    if status != 200:
        raise Problem(value.get("error") or f"HTTP {status}")
    say("The Room is open in the app.")
    return OK


def cmd_guide(_args) -> int:
    try:
        text = GUIDE.read_text(encoding="utf-8")
    except OSError:
        raise Problem(f"Missing {GUIDE}.")
    say(re.sub(r"\A---\n.*?\n---\n", "", text, flags=re.S).replace(COMMAND_MARK, command_path()).strip())
    return OK


def voice_settings(command) -> dict:
    """agy settings for this session only. Default mode, so commands run outside the sandbox (which has no network
    and couldn't reach the app). Only the Room command is pre-approved; agy asks before any other."""
    return {"agentMode": "", "toolPermission": "request-review", "enableTerminalSandbox": False,
            "permissions": {"allow": [f"command({command})"]}}


def cmd_voice(args) -> int:
    server = Server()
    agy = str((server.cfg.get("bins") or {}).get("gemini") or "").strip()
    agy = os.path.expanduser(agy) if agy else (shutil.which("agy") or str(Path.home() / ".local" / "bin" / "agy"))
    if not (os.path.isfile(agy) or shutil.which(agy)):
        raise Problem("agy isn't installed on this device.")
    if not (AGENT_FILE.is_file() and INSTALLED.is_file()):
        raise Problem(f"The voice assistant isn't installed yet. Run once: bash {REPO}/room/install.sh")
    command = [agy, "--agent", AGENT_NAME, "--settings", json.dumps(voice_settings(command_path()))] + args.agy_args
    if args.print_command:
        say(json.dumps(command, ensure_ascii=False))
        return OK
    for key in GEMINI_KEYS:
        if os.environ.pop(key, None):
            say(f"Ignoring {key} for this session, so agy uses your plan and voice works.")
    folder = DATA / "workdir"          # the empty folder agy was first signed in from, so it's already trusted
    folder.mkdir(parents=True, exist_ok=True)
    os.chdir(folder)
    say("Starting Agy. Press F6 (or type /voice live) to talk, F7 to hang up.")
    os.execvp(command[0], command)


def build_parser():
    p = argparse.ArgumentParser(prog="aigc-room", allow_abbrev=False,
                                description="Use AI Group Chat's shared Room from any shell on this device.")
    sub = p.add_subparsers(dest="cmd", metavar="command", required=True)

    def add(name, fn, text):
        c = sub.add_parser(name, help=text, description=text, allow_abbrev=False)
        c.set_defaults(fn=fn)
        return c

    ask = add("ask", cmd_ask, "pass a request to one or more AIs and print what they reply")
    ask.add_argument("who", help="claude, gpt, gemini, a seat's name, several with commas, or all")
    ask.add_argument("text", nargs="+", help="the request, or - to read it from standard input")
    ask.add_argument("--no-wait", action="store_true", help="don't wait; print how to collect the reply later")
    log = add("log", cmd_log, "write a line in the Room (no AI runs)")
    log.add_argument("text", nargs="+", help="the line, or - to read it from standard input")
    for c in (ask, log):
        c.add_argument("--as", dest="name", metavar="NAME", help="who you are, for example Duet (or set AIGC_ROOM_NAME)")
    wait = add("wait", cmd_wait, "collect the replies to an earlier request")
    wait.add_argument("seq", type=lambda s: int(s.lstrip("#")), help="the request's number")
    for c in (ask, wait):
        c.add_argument("--timeout", type=float, default=900, metavar="SECONDS", help="how long to wait (default 900)")
    read = add("read", cmd_read, "print messages from the Room")
    read.add_argument("--last", type=int, help="the newest N messages (default 10)")
    read.add_argument("--since", type=int, default=0, metavar="SEQ", help="only messages after this number")
    read.add_argument("--only", type=lambda s: int(s.lstrip("#")), metavar="SEQ", help="one message, in full")
    read.add_argument("--full", action="store_true", help="don't shorten long messages")
    add("status", cmd_status, "who can be asked, who's replying, who has joined")
    add("stop", cmd_stop, "stop the reply that is running in the Room")
    add("open", cmd_open, "show the Room in the app")
    add("guide", cmd_guide, "print how an AI should use the Room")
    voice = add("voice", cmd_voice, "start the voice assistant (Agy), which only delegates and logs")
    voice.add_argument("--print-command", action="store_true", help="show the agy command instead of running it")
    voice.add_argument("agy_args", nargs="*", metavar="-- ARGS", help="extra options for agy, after --")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.fn(args)
    except Problem as e:
        print(f"aigc-room: {e}", file=sys.stderr, flush=True)
        return e.code
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return FAILED


if __name__ == "__main__":
    sys.exit(main())
