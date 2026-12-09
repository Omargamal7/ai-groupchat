"""Chat thread persistence and search."""

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aigc import config

_INDEX_LOCK = threading.RLock()
_INDEX_VERSION = 1


def chats_index_path() -> Path:
    """Path to the atomic lightweight chat index alongside config.CHATS_DIR."""
    return config.CHATS_DIR.parent / "chats_index.json"


def _atomic_write_private_json(path: Path, data: Any) -> None:
    """Write JSON atomically with private 0o600 permissions (temp file + os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-idx-", suffix=".json")
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _valid_index_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    return (
        isinstance(entry.get("id"), str)
        and bool(entry["id"])
        and isinstance(entry.get("title"), str)
        and isinstance(entry.get("count"), int)
        and isinstance(entry.get("cli_sessions"), int)
        and isinstance(entry.get("mtime_ns"), int)
        and isinstance(entry.get("size"), int)
    )


def _public_index_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": entry["id"],
        "title": entry.get("title") or "(empty chat)",
        "created": entry.get("created"),
        "count": int(entry.get("count") or 0),
        "cli_sessions": int(entry.get("cli_sessions") or 0),
    }


def _summary_from_chat_dict(d: Any, mtime_ns: int, size: int) -> Optional[Dict[str, Any]]:
    if not isinstance(d, dict) or not isinstance(d.get("messages", []), list):
        return None
    cid = d.get("id")
    if not isinstance(cid, str) or not cid:
        return None
    art = extract_chat_artifacts(d)
    return {
        "id": cid,
        "title": d.get("title") or "(empty chat)",
        "created": d.get("created"),
        "count": len(d.get("messages", [])),
        "cli_sessions": len(art["cli_sessions"]),
        "mtime_ns": int(mtime_ns),
        "size": int(size),
    }


def _summarize_chat_file(path: Path, mtime_ns: int, size: int) -> Optional[Dict[str, Any]]:
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return _summary_from_chat_dict(d, mtime_ns, size)


def _read_index_locked() -> Tuple[Dict[str, Dict[str, Any]], bool]:
    idx_path = chats_index_path()
    if not idx_path.is_file():
        return {}, False
    try:
        raw = json.loads(idx_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}, False
    if not isinstance(raw, dict) or raw.get("version") != _INDEX_VERSION:
        return {}, False
    chats_map = raw.get("chats")
    if not isinstance(chats_map, dict):
        return {}, False
    clean: Dict[str, Dict[str, Any]] = {}
    valid = True
    for key, entry in chats_map.items():
        if isinstance(key, str) and _valid_index_entry(entry):
            clean[key] = entry
        else:
            valid = False
    return clean, valid


def _write_index_locked(chats_map: Dict[str, Dict[str, Any]]) -> None:
    _atomic_write_private_json(
        chats_index_path(),
        {"version": _INDEX_VERSION, "chats": chats_map},
    )


def _upsert_index_entry(chat_id: str, summary: Dict[str, Any]) -> None:
    with _INDEX_LOCK:
        chats_map, _ = _read_index_locked()
        chats_map[chat_id] = summary
        try:
            _write_index_locked(chats_map)
        except OSError:
            pass


def _remove_index_entry(chat_id: str) -> None:
    with _INDEX_LOCK:
        chats_map, valid = _read_index_locked()
        if chat_id in chats_map:
            chats_map.pop(chat_id, None)
            try:
                _write_index_locked(chats_map)
            except OSError:
                pass
        elif not valid and chats_index_path().exists():
            # Leave corrupt index for lazy rebuild on next list_chats().
            pass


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
        self.team_board = None  # optional serialized team DAG board dict
        self.patches = []       # list of serialized PatchArtifact dicts

    def find(self, seq):
        for m in self.messages:
            if m.get("seq") == seq:
                return m
        return None

    @property
    def path(self) -> Path:
        return config.CHATS_DIR / f"{self.id}.json"

    def add(self, role, text, kind="msg", meta=None, save=True) -> dict:
        previous_seq, previous_title = self.seq, self.title
        self.seq += 1
        m = {"seq": self.seq, "role": role, "kind": kind, "text": text, "ts": time.time(), "meta": meta or {}}
        self.messages.append(m)
        if not self.title and role == "user" and kind == "msg":
            self.title = re.sub(r"\s+", " ", text).strip()[:70]
        if save:
            try:
                self.save()
            except Exception:
                self.messages.pop()
                self.seq, self.title = previous_seq, previous_title
                raise
        return m

    def recover_interrupted_retry(self):
        """Clear persisted retry markers only when no foreground job is active."""
        interrupted = [m for m in self.messages
                       if isinstance(m.get("meta"), dict) and m["meta"].get("retrying")]
        if not interrupted:
            return False
        for m in interrupted:
            m["meta"].pop("retrying", None)
            m["meta"]["retry_interrupted"] = True
        self.rev += 1
        self.save()
        return True

    def save(self) -> None:
        payload = {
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
            "team_board": self.team_board if isinstance(self.team_board, dict) else None,
            "patches": list(self.patches) if isinstance(self.patches, list) else [],
        }
        config.atomic_write_json(self.path, payload)
        try:
            st = self.path.stat()
            summary = _summary_from_chat_dict(payload, st.st_mtime_ns, st.st_size)
            if summary is not None:
                _upsert_index_entry(self.id, summary)
        except OSError:
            pass

    @classmethod
    def load(cls, chat_id):
        if not re.fullmatch(r"[\w-]+", chat_id or ""):
            return None
        p = config.CHATS_DIR / f"{chat_id}.json"
        if not p.exists():
            return None
        try:
            raw = p.read_bytes()
        except OSError:
            print(f"[warn] could not read chat {chat_id}", file=sys.stderr)
            return None
        try:
            d = json.loads(raw)
            if not isinstance(d, dict) or d.get("id") != chat_id:
                raise ValueError("invalid chat identity")
            messages = d.get("messages", [])
            if not isinstance(messages, list) or any(not isinstance(m, dict) or
                    not isinstance(m.get("seq"), int) or not isinstance(m.get("role"), str)
                    or not isinstance(m.get("text"), str) or not isinstance(m.get("kind"), str)
                    for m in messages):
                raise ValueError("invalid messages")
            seq = d.get("seq", len(messages))
            if not isinstance(seq, int) or seq < max((m["seq"] for m in messages), default=0):
                raise ValueError("invalid message sequence")
            c = cls(d["id"], d.get("panel"))
            c.title = d.get("title", "")
            c.created = d.get("created", time.time())
            c.messages = d.get("messages", [])
            c.seq = d.get("seq", len(c.messages))
            c.rev = int(d.get("rev") or 0)
            c.memo = d.get("memo") if isinstance(d.get("memo"), dict) else {}
            c.goal = config.clean_brief(d.get("goal"))
            c.steering = config.clean_brief(d.get("steering"))
            raw_board = d.get("team_board")
            c.team_board = raw_board if isinstance(raw_board, dict) else None
            raw_patches = d.get("patches")
            c.patches = [dict(item) for item in raw_patches if isinstance(item, dict)] if isinstance(raw_patches, list) else []
        except (ValueError, TypeError, KeyError, AttributeError, UnicodeError):
            # Preserve the exact bytes before removing the corrupt active entry.
            config.preserve_corrupt(p, raw)
            p.unlink(missing_ok=True)
            _remove_index_entry(chat_id)
            return None
        return c


def extract_chat_artifacts(chat_data):
    """Collect deduplicated CLI session refs and verification trace IDs from a chat dict."""
    cli_sessions = []
    seen_cli = set()
    trace_ids = []
    seen_traces = set()
    messages = (chat_data or {}).get("messages") if isinstance(chat_data, dict) else []
    if not isinstance(messages, list):
        messages = []

    def _add_cli(ref):
        if not isinstance(ref, dict):
            return
        cli = str(ref.get("cli") or "").strip().lower()
        sid = str(ref.get("id") or "").strip()
        if cli and sid and (cli, sid) not in seen_cli:
            seen_cli.add((cli, sid))
            cli_sessions.append({"cli": cli, "id": sid})

    def _add_trace(tid):
        s = str(tid or "").strip()
        if s and s not in seen_traces:
            seen_traces.add(s)
            trace_ids.append(s)

    for m in messages:
        if not isinstance(m, dict):
            continue
        meta = m.get("meta")
        if not isinstance(meta, dict):
            continue
        _add_cli(meta.get("cli_session"))
        variants = meta.get("variants")
        for v in (variants if isinstance(variants, list) else ()):
            if isinstance(v, dict):
                vmeta = v.get("meta")
                if isinstance(vmeta, dict):
                    _add_cli(vmeta.get("cli_session"))
        vfy = meta.get("verification")
        if isinstance(vfy, dict):
            _add_trace(vfy.get("trace_id"))
        _add_trace(meta.get("trace_id"))
    return {"cli_sessions": cli_sessions, "trace_ids": trace_ids}


def delete_chat(chat_id):
    """Delete a single chat thread JSON and its uploads directory.

    Returns metadata including any linked CLI sessions and trace IDs found before deletion.
    Raises ValueError if chat_id is invalid.
    """
    if not re.fullmatch(r"[\w-]+", chat_id or ""):
        raise ValueError(f"Invalid chat_id: {chat_id!r}")
    p = config.CHATS_DIR / f"{chat_id}.json"
    existed = p.exists()
    artifacts = {"cli_sessions": [], "trace_ids": []}
    if existed:
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            artifacts = extract_chat_artifacts(d)
        except (OSError, ValueError, TypeError):
            pass
        try:
            p.unlink(missing_ok=True)
        except OSError:
            existed = False
    _remove_index_entry(chat_id)
    uploads_removed = False
    raw_up = config.UPLOADS_DIR / chat_id
    try:
        if raw_up.is_symlink():
            raw_up.unlink(missing_ok=True)
            uploads_removed = True
        else:
            up_root = config.UPLOADS_DIR.resolve()
            up_dir = raw_up.resolve()
            if up_dir.parent == up_root and up_dir.exists() and up_dir.is_dir():
                shutil.rmtree(up_dir)
                uploads_removed = True
    except OSError:
        pass
    return {
        "chat_id": chat_id,
        "deleted": existed,
        "uploads_removed": uploads_removed,
        "cli_sessions": artifacts["cli_sessions"],
        "trace_ids": artifacts["trace_ids"],
    }


def list_chats():
    with _INDEX_LOCK:
        disk: Dict[str, Tuple[Path, int, int]] = {}
        try:
            with os.scandir(config.CHATS_DIR) as entries:
                for ent in entries:
                    if not ent.name.endswith(".json"):
                        continue
                    try:
                        if not ent.is_file():
                            continue
                        st = ent.stat()
                    except OSError:
                        continue
                    disk[ent.name[:-5]] = (Path(ent.path), st.st_mtime_ns, st.st_size)
        except OSError:
            return []

        index_chats, valid_index = _read_index_locked()
        dirty = not valid_index

        for cid in list(index_chats):
            if cid not in disk:
                index_chats.pop(cid, None)
                dirty = True

        for cid, (path, mtime_ns, size) in disk.items():
            entry = index_chats.get(cid)
            if entry is not None and entry.get("mtime_ns") == mtime_ns and entry.get("size") == size:
                continue
            summary = _summarize_chat_file(path, mtime_ns, size)
            if summary is not None:
                index_chats[cid] = summary
            else:
                index_chats.pop(cid, None)
            dirty = True

        if dirty:
            try:
                _write_index_locked(index_chats)
            except OSError:
                pass

        return [
            _public_index_entry(index_chats[cid])
            for cid in sorted(index_chats, key=lambda c: f"{c}.json", reverse=True)
        ]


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
        if not isinstance(d, dict) or not isinstance(d.get("messages", []), list):
            continue
        title = d.get("title") or "(empty chat)"
        base = {"chat": d.get("id"), "title": title}
        found = False
        for m in d.get("messages", []):
            if not isinstance(m, dict):
                continue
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
