"""Workspace directory snapshot diffing for Full access change notes."""

import os
import stat
from pathlib import Path

from aigc import config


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
            if len(entries) >= config.SNAP_MAX_ENTRIES:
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
            if is_dir and e.name not in config.SNAP_SKIP_DIRS:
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
        take = names[:max(0, config.FILES_NOTE_MAX - shown)]
        shown += len(take)
        more = len(names) - len(take)
        parts.append(f"{label} " + ", ".join(take) + (f" (+{more} more)" if more else ""))
    if not parts:
        return ""
    end = {"ok": "", "pass": "", "error": " (the turn ended with an error)", "stopped": " (the turn was stopped)"}.get(outcome, "")
    cap = " Only the first 5000 entries were checked." if diff.get("capped") else ""
    return (f"Files changed in {root} during {who}'s turn{end}: " + "; ".join(parts) + "." + cap +
            " Only this folder is checked; changes elsewhere on the device aren't listed.")
