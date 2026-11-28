"""Chat thread persistence and search."""

import json
import re
import time
import uuid
from pathlib import Path

from aigc import config


class Chat:
    def __init__(self, chat_id=None, panel=None):
        self.id = chat_id or time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        self.title = ""
        self.created = time.time()
        self.messages = []
        self.seq = 0
        self.panel = config.clean_panel(panel)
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
        return config.CHATS_DIR / f"{self.id}.json"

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
        config.atomic_write_json(
            self.path,
            {
                "id": self.id,
                "title": self.title,
                "created": self.created,
                "seq": self.seq,
                "rev": self.rev,
                "memo": self.memo,
                "goal": self.goal,
                "steering": self.steering,
                "panel": self.panel,
                "messages": self.messages,
            },
        )

    @classmethod
    def load(cls, chat_id):
        if not re.fullmatch(r"[\w-]+", chat_id or ""):
            return None
        p = config.CHATS_DIR / f"{chat_id}.json"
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
        c.goal = config.clean_brief(d.get("goal"))
        c.steering = config.clean_brief(d.get("steering"))
        return c


def list_chats():
    out = []
    for p in sorted(config.CHATS_DIR.glob("*.json"), reverse=True):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out.append({
                "id": d["id"],
                "title": d.get("title") or "(empty chat)",
                "created": d.get("created"),
                "count": len(d.get("messages", [])),
            })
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
    for p in sorted(config.CHATS_DIR.glob("*.json"), reverse=True):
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
