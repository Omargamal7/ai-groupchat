"""The Room: one shared thread that every AI on this device can use.

The app runs its own participants as usual. Any other AI (a voice assistant, a CLI session in another
terminal, or a web/phone AI with a shell here through Desktop Commander) joins as a *guest*, through the
`aigc-room` command or the `/api/room*` endpoints:

- `log`     writes a line. No model runs, so it costs nothing.
- `ask`     hands a request to named participants. The request and every reply land in the thread, so the
            record is kept by the app and never depends on an assistant remembering to write it down.
- `view`    reads the thread; `answer` collects the replies to one request.

Every function takes the running `App` and uses its `state_lock` and its one-job-at-a-time rule.
"""

import hashlib
import re
import uuid

from aigc import config
from aigc.chat.prompts import history_text, is_guest
from aigc.storage.chats import Chat

TITLE = "Room"
NAME_MAX = 40
LOG_MAX = 8000
ASK_MAX = 20000
VIEW_MAX = 200                 # most messages returned by one read
REPLY_KINDS = ("msg", "pass", "error")
HIDDEN_KINDS = ("files",)      # changed-files notes are for the app's own participants
OPENED = ("The Room is open. Any AI on this device can log here, read it, or ask someone in this lineup. "
          "Requests run one at a time and only the AI that was asked replies.")


class RoomBusy(RuntimeError):
    """Another reply is still running; the caller may try again."""


# -- input -------------------------------------------------------------------------------------------------
def clean_name(raw, user_name="") -> str:
    """A guest's display name. It can't be the person's own name or one of the app's labels."""
    name = re.sub(r"[\x00-\x1f\x7f\[\]()<>]", " ", str(raw or ""))
    name = re.sub(r"\s+", " ", name).strip()[:NAME_MAX].strip()
    if not re.search(r"\w", name):
        raise ValueError("Say who you are, for example: Duet.")
    reserved = {"user", "you", "system", "app note", "app", "room", "all", "everyone"}
    if user_name:
        reserved.add(str(user_name).strip().lower())
    if name.lower() in reserved:
        raise ValueError(f"'{name}' isn't available as a guest name. Use your own name, for example: Duet.")
    return name


def guest_role(name) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32].strip("-")
    return "guest-" + (slug or hashlib.sha256(name.encode("utf-8")).hexdigest()[:10])


def clean_text(raw, limit) -> str:
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", str(raw or "").replace("\r\n", "\n")).strip()
    if not text:
        raise ValueError("The message is empty.")
    if len(text) > limit:
        raise ValueError(f"The message is over {limit} characters. Shorten it.")
    return text


def resolve_targets(app, panel, to) -> list:
    """Participant ids for what someone said out loud: ids, 'codex', 'Opus', 'claude and gpt', 'all'."""
    meta = app._agent_meta()
    on = [a for a in panel["order"] if panel["agents"][a].get("enabled")]
    names = {a: str((meta.get(a) or {}).get("name") or a) for a in panel["order"]}
    here = ", ".join(names[a] for a in on) or "nobody"
    whole = [str(x) for x in to] if isinstance(to, (list, tuple)) else [str(to or "")]
    tokens = []
    for item in whole:
        # A seat's own name may hold a comma or "and", so try it whole before splitting.
        if any(item.strip().lstrip("@").lower() == n.lower() for n in names.values()):
            tokens.append(item)
        else:
            tokens += re.split(r"[,;+&]|\band\b", item, flags=re.I)
    found = []
    for raw in tokens:
        want = raw.strip().lstrip("@").strip().lower()
        if not want:
            continue
        alias = config.MENTION_ALIASES.get(want)
        if alias == "all":
            hits = on
        elif alias or want in names:
            hits = [alias or want]
        else:
            hits = [a for a in names if names[a].lower() == want]
            for pool in (on, names):           # whoever is on wins; otherwise say "switched off", not "unknown"
                hits = (hits or [a for a in pool if names[a].lower().startswith(want)]
                        or [a for a in pool if want in names[a].lower()])
            if len(hits) > 1:
                raise ValueError(f"'{raw.strip()}' could be {' or '.join(names[a] for a in hits)}. Say which one.")
        if not hits:
            raise ValueError(f"There's no '{raw.strip()}' to ask. In the Room now: {here}. Guests can't be run "
                             "from here; they see what you log the next time they read the Room.")
        for a in hits:
            if a not in on:
                raise ValueError(f"{names.get(a, a)} is switched off in the Room. Turn it on in the app. "
                                 f"In the Room now: {here}.")
            if a not in found:
                found.append(a)
    if not found:
        raise ValueError(f"Say who to ask. In the Room now: {here}.")
    return [a for a in panel["order"] if a in found]


# -- the thread (all need state_lock) ----------------------------------------------------------------------
def _find(app):
    rid = str(app.cfg.get("room_chat") or "")
    if not rid:
        return None
    if app.chat.id == rid:
        return app.chat
    chat = Chat.load(rid)
    if chat is not None:
        app._peek_chat_panel_extras(chat)      # settings that Chat.load drops; saving without them would lose them
        chat.panel = app._normalize_panel(chat.panel)
    return chat


def _ensure(app):
    chat = _find(app)
    if chat is not None:
        return chat
    panel = app._normalize_panel(config.DEFAULT_PANEL)
    for aid, st in panel["agents"].items():    # start with the three AIs; add seats from the app
        st["enabled"] = aid in config.AGENT_IDS
    app._apply_global_full_defaults(panel, explicit=False)
    chat = Chat(panel=panel)
    app._copy_panel_extras(chat.panel, panel)
    chat.panel = app._normalize_panel(chat.panel)
    chat.title = TITLE
    chat.add("system", OPENED, kind="system")  # also keeps the thread from being cleaned up as an empty one
    app.cfg["room_chat"] = chat.id
    app.save_cfg()
    return chat


def _label(app, m) -> str:
    meta = m.get("meta") or {}
    if m["role"] == "user":
        return app.cfg.get("user_name") or "User"
    if m.get("kind") == "system":
        return "App"
    return (app._agent_meta().get(m["role"]) or {}).get("name") or meta.get("agent_name") or m["role"]


def _entry(app, m) -> dict:
    meta = m.get("meta") or {}
    out = {"seq": m["seq"], "who": _label(app, m), "role": m["role"], "kind": m["kind"], "ts": m.get("ts"),
           "text": history_text(m)}
    if is_guest(m["role"]):
        out["guest"] = True
    for key in ("via", "to_names", "model"):
        if meta.get(key):
            out[key] = meta[key]
    if meta.get("stopped"):
        out["stopped"] = True
    return out


# -- what guests can do ------------------------------------------------------------------------------------
def open_room(app) -> dict:
    """Create the Room if needed and make it the open thread."""
    with app.state_lock:
        if app.busy and not (app.chat.id == app.cfg.get("room_chat")):
            raise RoomBusy("The AIs are still replying in another thread.")
        chat = _ensure(app)
        if app.chat.id != chat.id:
            app._show_chat(chat)
        cid = chat.id
    app._bump_state("state", {"chat_id": cid})
    return {"ok": True, "chat_id": cid}


def log(app, name, text) -> dict:
    name = clean_name(name, app.cfg.get("user_name"))
    text = clean_text(text, LOG_MAX)
    with app.state_lock:
        chat = _ensure(app)
        seq = chat.add(guest_role(name), text, meta={"agent_name": name, "guest": True})["seq"]
        cid = chat.id
    app._bump_state("state", {"chat_id": cid, "seq": seq})
    return {"ok": True, "seq": seq, "chat_id": cid}


def ask(app, name, to, text) -> dict:
    """Pass a request on to the named participants. Nobody else replies."""
    name = clean_name(name, app.cfg.get("user_name"))
    text = clean_text(text, ASK_MAX)
    with app.state_lock:
        if app.busy:
            raise RoomBusy("The AIs are still replying.")
        chat = _ensure(app)
        if chat.panel.get("conversation_mode") == "team":
            raise ValueError("The Room is in orchestrated mode. Switch it to direct chat in the app first.")
        targets = resolve_targets(app, chat.panel, to)
        names = app._agent_meta()
        to_names = [str((names.get(a) or {}).get("name") or a) for a in targets]
        if app.chat.id != chat.id:
            app._show_chat(chat)
    ask_id = uuid.uuid4().hex[:12]
    ok, err = app.start_turn(text, "reply", targets=targets, expect_chat=chat.id,
                             meta={"via": name, "to": targets, "to_names": to_names, "ask_id": ask_id})
    if not ok:
        with app.state_lock:
            busy = app.busy or app.chat.id != chat.id
        raise (RoomBusy if busy else ValueError)(err)
    with app.state_lock:
        seq = next(m["seq"] for m in reversed(chat.messages) if (m.get("meta") or {}).get("ask_id") == ask_id)
    return {"ok": True, "seq": seq, "to": targets, "to_names": to_names, "chat_id": chat.id}


def answer(app, seq) -> dict:
    """Replies to request #seq so far, and whether more can still come."""
    with app.state_lock:
        chat = _find(app)
        req = chat.find(seq) if chat is not None else None
        meta = (req or {}).get("meta") or {}
        if not req or not meta.get("ask_id"):
            raise LookupError(f"There's no request #{seq} in the Room.")
        # A later request or message from the user starts a new turn, so this one is over by then.
        # Messages injected into the running turn ("queued") don't end it.
        end = next((m["seq"] for m in chat.messages if m["seq"] > seq and m["role"] == "user"
                    and not (m.get("meta") or {}).get("queued")), None)
        first = {}
        for m in chat.messages:
            if m["seq"] > seq and (end is None or m["seq"] < end) and m["role"] in meta["to"] and m["kind"] in REPLY_KINDS:
                first.setdefault(m["role"], m)
        running = app.busy and app.chat.id == chat.id and end is None
        waiting = [n for a, n in zip(meta["to"], meta["to_names"]) if a not in first]
        return {"seq": seq, "to_names": meta["to_names"], "done": not waiting or not running, "waiting": waiting,
                "replies": [_entry(app, m) for m in sorted(first.values(), key=lambda m: m["seq"])]}


def view(app, since=0, last=0) -> dict:
    """The Room for reading. Never creates it and never runs a model."""
    with app.state_lock:
        chat = _find(app)
        names = app._agent_meta()
        working = [str((names.get(a) or {}).get("name") or a) for a in app.typing]
        out = {"exists": chat is not None, "busy": app.busy, "working": working, "open": False, "seq": 0,
               "title": "", "can_ask": [], "off": [], "guests": [], "messages": [], "total": 0}
        if chat is None:
            return out
        shown = [m for m in chat.messages if m["kind"] not in HIDDEN_KINDS]
        guests = {}
        for m in chat.messages:
            if is_guest(m["role"]):
                guests[_label(app, m)] = m.get("ts")
            via = (m.get("meta") or {}).get("via")
            if via:
                guests[via] = m.get("ts")
        picked = [m for m in shown if m["seq"] > since]
        if last > 0:
            picked = picked[-min(VIEW_MAX, last):]
        else:                                  # catching up reads forward, so nothing is skipped
            picked = picked[:VIEW_MAX] if since else picked[-VIEW_MAX:]
        label = {a: str((names.get(a) or {}).get("name") or a) for a in chat.panel["order"]}
        out.update(open=app.chat.id == chat.id, seq=chat.seq, title=chat.title, total=len(shown),
                   can_ask=[label[a] for a in chat.panel["order"] if chat.panel["agents"][a].get("enabled")],
                   off=[label[a] for a in chat.panel["order"] if not chat.panel["agents"][a].get("enabled")],
                   guests=[{"name": n, "last": ts} for n, ts in sorted(guests.items(), key=lambda kv: -(kv[1] or 0))],
                   messages=[_entry(app, m) for m in picked])
        return out


def stop(app) -> dict:
    """Stop a reply running in the Room. Another thread's work is left alone."""
    with app.state_lock:
        here = app.busy and app.chat.id == app.cfg.get("room_chat")
    if here:
        app.stop()
    return {"ok": True, "stopped": bool(here)}
