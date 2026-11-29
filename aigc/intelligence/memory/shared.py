"""Shared user memory loading and ALWAYS/KIDS section gating."""

import re

from aigc import config

MEM_STATE = {"kids": "auto"}     # per-message override: auto | on | off


def read_memory() -> str:
    try:
        return config.MEMORY_PATH.read_text(encoding="utf-8")
    except OSError:
        return ""


def split_memory(text):
    """Return (always, kids) text. Lines before any heading count as ALWAYS."""
    always, kids = [], []
    cur = always
    for line in (text or "").splitlines():
        h = line.strip().upper()
        if h == config.MEM_ALWAYS_HEAD:
            cur = always
            continue
        if h == config.MEM_KIDS_HEAD:
            cur = kids
            continue
        cur.append(line)
    return "\n".join(always).strip(), "\n".join(kids).strip()


def memory_block(cfg, history, user, kids_mode=None):
    if cfg.get("memory_on") is False:
        return ""
    always, kids = split_memory(read_memory())
    last = ""
    for m in reversed(history or []):
        if m.get("role") == "user" and m.get("kind") == "msg":
            last = (m.get("text") or "").lower()
            break
    mode = MEM_STATE.get("kids", "auto") if kids_mode is None else kids_mode
    use_kids = mode == "on" or (mode == "auto" and any(
        re.search(r"(?<!\w)" + re.escape(str(k).strip().lower()) + r"(?!\w)", last)
        for k in (cfg.get("memory_keywords") or []) if str(k).strip()))
    parts = [t for t in (always, kids if use_kids else "") if t]
    if not parts:
        return ""
    return (f"Background notes about {user} (saved by {user}). Use them only when they help the question; "
            "do not recite them or mention them unless asked.\n" + "\n\n".join(parts))
