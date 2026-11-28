"""Read-only loaders for experience.jsonl and traces/. Never creates, chmods or writes anything.

(`Experience` and `TraceStore` are deliberately not used: their constructors mkdir/chmod the data dir.)
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Tuple, Union

MAX_FILE_BYTES = 32 * 1024 * 1024
MAX_TRACE_BYTES = 1024 * 1024
MAX_TRACE_FILES = 2000


def default_home() -> Path:
    return Path(os.environ.get("AI_GROUPCHAT_HOME") or (Path.home() / ".ai-groupchat"))


def read_experience(path: Union[str, Path]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Rows of a JSONL file in file order, skipping blank and malformed lines. Returns (rows, stats)."""
    p = Path(path)
    stats: Dict[str, Any] = {"path": str(p), "found": False, "lines": 0, "malformed": 0, "rows": 0, "note": ""}
    try:
        if p.is_symlink() or not p.is_file():
            stats["note"] = "missing or not a regular file"
            return [], stats
        if p.stat().st_size > MAX_FILE_BYTES:
            stats["note"] = f"file larger than {MAX_FILE_BYTES} bytes; not read"
            return [], stats
        text = p.read_bytes().decode("utf-8", "replace")
    except OSError as e:
        stats["note"] = f"unreadable: {e}"
        return [], stats
    stats["found"] = True
    rows: List[Dict[str, Any]] = []
    for raw in text.splitlines():
        s = raw.strip()
        if not s:
            continue
        stats["lines"] += 1
        try:
            obj = json.loads(s)
        except ValueError:
            stats["malformed"] += 1
            continue
        if isinstance(obj, dict):
            rows.append(obj)
        else:
            stats["malformed"] += 1
    stats["rows"] = len(rows)
    return rows, stats


def read_traces(directory: Union[str, Path]) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """Trace JSON files keyed by trace_id (symlinks, oversized and malformed files are skipped)."""
    d = Path(directory)
    stats: Dict[str, Any] = {"path": str(d), "found": False, "files": 0, "skipped": 0, "traces": 0, "note": ""}
    traces: Dict[str, Dict[str, Any]] = {}
    try:
        if d.is_symlink() or not d.is_dir():
            stats["note"] = "missing or not a directory"
            return traces, stats
        entries = sorted(os.scandir(str(d)), key=lambda e: e.name)
    except OSError as e:
        stats["note"] = f"unreadable: {e}"
        return traces, stats
    stats["found"] = True
    for entry in entries[:MAX_TRACE_FILES]:
        if not entry.name.endswith(".json"):
            continue
        stats["files"] += 1
        try:
            if entry.is_symlink() or not entry.is_file() or entry.stat().st_size > MAX_TRACE_BYTES:
                stats["skipped"] += 1
                continue
            obj = json.loads(Path(entry.path).read_bytes().decode("utf-8", "replace"))
        except (OSError, ValueError):
            stats["skipped"] += 1
            continue
        if isinstance(obj, dict) and obj.get("trace_id"):
            traces[str(obj["trace_id"])] = obj
        else:
            stats["skipped"] += 1
    stats["traces"] = len(traces)
    if len(entries) > MAX_TRACE_FILES:
        stats["note"] = f"only the first {MAX_TRACE_FILES} files were read"
    return traces, stats


def chronological(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Rows ordered by `ts` (ISO strings sort correctly); ties and missing ts keep file order."""
    return [r for _i, r in sorted(enumerate(rows), key=lambda t: (str(t[1].get("ts") or ""), t[0]))]
