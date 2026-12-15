"""Hermes progressive Markdown skills loader (Python 3.9+ stdlib-only).

Discovers `*.md` skills under `config.SKILLS_DIR` (or a custom directory) with
lightweight frontmatter metadata (`name`, `description`, `triggers`) and loads
full skill bodies only when explicitly invoked (`$skill-id`, `/skill:skill-id`)
or matched by a trigger keyword.
"""

import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from aigc import config

MAX_SKILL_BYTES = 64 * 1024  # 64 KiB cap per skill file
_RECORD_CACHE_MAX = 256
_RECORD_CACHE_LOCK = threading.Lock()
_RECORD_CACHE: Dict[Tuple[str, int, int, int], Tuple[Dict[str, Any], str]] = {}

_EXPLICIT_REF_RE = re.compile(
    r"(?:(?<![\w$])\$([a-z0-9][a-z0-9._-]{0,63})|(?<![\w/])/skill:([a-z0-9][a-z0-9._-]{0,63}))(?![\w.-])",
    re.IGNORECASE,
)
_SKILL_ID_CLEAN_RE = re.compile(r"[^a-z0-9._-]+")


def clear_skills_cache() -> None:
    """Clear the parsed skill-file cache."""
    with _RECORD_CACHE_LOCK:
        _RECORD_CACHE.clear()


def _normalize_skill_id(raw: str) -> str:
    cleaned = _SKILL_ID_CLEAN_RE.sub("-", str(raw or "").strip().lower()).strip("-.")
    return cleaned[:64]


def _unquote(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1].strip()
    return s


def _split_inline_list(raw: str) -> List[str]:
    """Parse comma-separated items or `[a, "b", 'c']` without PyYAML."""
    s = raw.strip()
    if s.startswith("[") and s.endswith("]"):
        s = s[1:-1].strip()
    if not s:
        return []
    items: List[str] = []
    cur: List[str] = []
    quote: Optional[str] = None
    for ch in s:
        if quote:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
        elif ch in ("'", '"'):
            quote = ch
        elif ch == ",":
            token = _unquote("".join(cur))
            if token:
                items.append(token)
            cur = []
        else:
            cur.append(ch)
    tail = _unquote("".join(cur))
    if tail:
        items.append(tail)
    return items


def parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    """Parse lightweight YAML-like frontmatter (`name`, `description`, `triggers`).

    Returns `(metadata_dict, markdown_body)`. Never requires third-party packages.
    """
    if not isinstance(text, str):
        return {}, ""
    src = text.lstrip("\ufeff")
    lines = src.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, src.strip()

    end_idx: Optional[int] = None
    for i in range(1, len(lines)):
        stripped = lines[i].strip()
        if stripped in ("---", "..."):
            end_idx = i
            break
    if end_idx is None:
        return {}, src.strip()

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1 :]).strip()

    meta: Dict[str, Any] = {}
    triggers: List[str] = []
    in_triggers_list = False

    for raw_line in fm_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if in_triggers_list:
            if stripped.startswith("- ") or stripped == "-":
                item = _unquote(stripped[1:].strip())
                if item:
                    triggers.append(item)
                continue
            # Indented continuation stopped when a new key begins.
            if ":" in stripped and not raw_line.startswith((" ", "\t")):
                in_triggers_list = False
            elif ":" in stripped:
                in_triggers_list = False
            else:
                continue

        if ":" not in raw_line:
            continue
        key, val = raw_line.split(":", 1)
        k = key.strip().lower()
        v = val.strip()
        if k in ("name", "description"):
            meta[k] = _unquote(v)
        elif k == "triggers":
            if v:
                triggers.extend(_split_inline_list(v))
                in_triggers_list = False
            else:
                in_triggers_list = True

    if triggers:
        seen = set()
        deduped: List[str] = []
        for t in triggers:
            tl = t.lower()
            if tl not in seen:
                seen.add(tl)
                deduped.append(t)
        meta["triggers"] = deduped
    else:
        meta["triggers"] = []

    return meta, body


def _resolve_skills_dir(skills_dir: Optional[Union[str, Path]] = None) -> Path:
    if skills_dir is None:
        return Path(config.SKILLS_DIR)
    return Path(skills_dir)


def _discover_skill_entries(
    skills_dir: Optional[Union[str, Path]] = None,
) -> List[Tuple[str, Path, int, int, int]]:
    """Safely discover `*.md` skill files under `skills_dir` with stat signatures.

    Returns `(skill_id, resolved_path, size_bytes, mtime_ns, ino)` tuples.
    Ignores dotfiles, symlinks resolving outside `skills_dir`, broken links,
    non-regular files, and files exceeding `MAX_SKILL_BYTES` (64 KiB).
    """
    root = _resolve_skills_dir(skills_dir)
    if not root.exists() or not root.is_dir():
        return []
    try:
        root_resolved = root.resolve(strict=True)
    except OSError:
        return []

    found: List[Tuple[str, Path, int, int, int]] = []
    seen_ids = set()
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return []

    for entry in entries:
        name = entry.name
        if not name or name.startswith("."):
            continue
        if entry.suffix.lower() != ".md":
            continue
        try:
            resolved = entry.resolve(strict=True)
        except OSError:
            continue
        # Reject any symlink resolving outside skills_dir.
        try:
            resolved.relative_to(root_resolved)
        except ValueError:
            continue
        if resolved == root_resolved or not resolved.is_file():
            continue
        try:
            st = resolved.stat()
        except OSError:
            continue
        size_bytes = int(st.st_size)
        if size_bytes > MAX_SKILL_BYTES:
            continue
        skill_id = _normalize_skill_id(entry.stem)
        if not skill_id or skill_id in seen_ids:
            continue
        seen_ids.add(skill_id)
        found.append((skill_id, resolved, size_bytes, int(st.st_mtime_ns), int(st.st_ino)))
    return found


def _discover_skill_files(skills_dir: Optional[Union[str, Path]] = None) -> List[Tuple[str, Path, int]]:
    """Backward-compatible discovery returning `(skill_id, resolved_path, size_bytes)`."""
    return [(sid, p, sz) for sid, p, sz, _, _ in _discover_skill_entries(skills_dir)]


def _load_parsed_cached(
    path: Path,
    size_bytes: int,
    mtime_ns: Optional[int] = None,
    ino: Optional[int] = None,
) -> Optional[Tuple[Dict[str, Any], str]]:
    if mtime_ns is None or ino is None:
        try:
            st = path.stat()
            mtime_ns = int(st.st_mtime_ns)
            size_bytes = int(st.st_size)
            ino = int(st.st_ino)
        except OSError:
            return None

    key = (str(path), int(mtime_ns), int(size_bytes), int(ino))
    with _RECORD_CACHE_LOCK:
        cached = _RECORD_CACHE.get(key)
    if cached is not None:
        return cached

    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    parsed = parse_frontmatter(raw)
    with _RECORD_CACHE_LOCK:
        if len(_RECORD_CACHE) >= _RECORD_CACHE_MAX and key not in _RECORD_CACHE:
            oldest = next(iter(_RECORD_CACHE))
            _RECORD_CACHE.pop(oldest, None)
        _RECORD_CACHE[key] = parsed
    return parsed


def _read_skill_record(
    skill_id: str,
    path: Path,
    size_bytes: int,
    include_body: bool,
    mtime_ns: Optional[int] = None,
    ino: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    parsed = _load_parsed_cached(path, size_bytes, mtime_ns=mtime_ns, ino=ino)
    if parsed is None:
        return None
    meta, body = parsed
    record: Dict[str, Any] = {
        "id": skill_id,
        "name": str(meta.get("name") or skill_id).strip()[:120] or skill_id,
        "description": str(meta.get("description") or "").strip()[:320],
        "triggers": list(meta.get("triggers") or []),
        "size_bytes": int(size_bytes),
    }
    if include_body:
        record["body"] = body
    return record


def list_skills(skills_dir: Optional[Union[str, Path]] = None) -> List[Dict[str, Any]]:
    """Return metadata-only compact catalog of discovered skills (no bodies)."""
    out: List[Dict[str, Any]] = []
    for skill_id, path, size_bytes, mtime_ns, ino in _discover_skill_entries(skills_dir):
        rec = _read_skill_record(skill_id, path, size_bytes, include_body=False, mtime_ns=mtime_ns, ino=ino)
        if rec is not None:
            out.append(rec)
    return out


def load_skill(skill_id: str, skills_dir: Optional[Union[str, Path]] = None) -> Optional[Dict[str, Any]]:
    """Load a single skill with its full markdown body by id, or return None."""
    target = _normalize_skill_id(skill_id)
    if not target:
        return None
    for sid, path, size_bytes, mtime_ns, ino in _discover_skill_entries(skills_dir):
        if sid == target:
            return _read_skill_record(sid, path, size_bytes, include_body=True, mtime_ns=mtime_ns, ino=ino)
    return None


def _extract_explicit_refs(text: str) -> List[str]:
    refs: List[str] = []
    seen = set()
    for m in _EXPLICIT_REF_RE.finditer(text or ""):
        raw = m.group(1) or m.group(2) or ""
        sid = _normalize_skill_id(raw)
        if sid and sid not in seen:
            seen.add(sid)
            refs.append(sid)
    return refs


def _trigger_matches(trigger: str, text: str) -> bool:
    t = str(trigger or "").strip()
    if not t or not text:
        return False
    escaped = re.escape(t)
    prefix = r"\b" if (t[0].isalnum() or t[0] == "_") else ""
    suffix = r"\b" if (t[-1].isalnum() or t[-1] == "_") else ""
    return bool(re.search(prefix + escaped + suffix, text, re.IGNORECASE))


def _truncate_text(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    suffix = "\n[… truncated]"
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)].rstrip() + suffix


def match_skills(
    text: str,
    skills_dir: Optional[Union[str, Path]] = None,
    max_skills: int = 2,
    max_chars: int = 4000,
) -> List[Dict[str, Any]]:
    """Progressively load full skill bodies only for explicit refs or trigger matches.

    Explicit references (`$skill-id` or `/skill:skill-id`) take precedence over
    trigger keyword matches. Output is capped at `max_skills` entries and at most
    `max_chars` total body characters across all returned skills.
    """
    if not isinstance(text, str) or not text.strip():
        return []
    max_skills = int(max_skills)
    max_chars = int(max_chars)
    if max_skills <= 0 or max_chars <= 0:
        return []

    discovered = _discover_skill_entries(skills_dir)
    if not discovered:
        return []

    by_id: Dict[str, Tuple[Path, int, int, int]] = {
        sid: (p, sz, mtime_ns, ino) for sid, p, sz, mtime_ns, ino in discovered
    }
    explicit_refs = _extract_explicit_refs(text)

    ordered_candidates: List[Tuple[str, str]] = []  # (skill_id, match_reason)
    chosen_ids = set()

    # 1. Explicit references first, in mention order.
    for ref in explicit_refs:
        if ref in by_id and ref not in chosen_ids:
            chosen_ids.add(ref)
            ordered_candidates.append((ref, "explicit"))

    # 2. Trigger keyword matches next (only if we still have room for more skills).
    if len(ordered_candidates) < max_skills:
        trigger_hits: List[Tuple[int, str]] = []
        for sid, path, size_bytes, mtime_ns, ino in discovered:
            if sid in chosen_ids:
                continue
            meta_rec = _read_skill_record(sid, path, size_bytes, include_body=False, mtime_ns=mtime_ns, ino=ino)
            if not meta_rec:
                continue
            hits = sum(1 for trig in meta_rec["triggers"] if _trigger_matches(trig, text))
            if hits > 0:
                trigger_hits.append((-hits, sid))
        trigger_hits.sort()
        for _, sid in trigger_hits:
            if sid not in chosen_ids:
                chosen_ids.add(sid)
                ordered_candidates.append((sid, "trigger"))

    results: List[Dict[str, Any]] = []
    remaining_chars = max_chars
    for sid, reason in ordered_candidates:
        if len(results) >= max_skills or remaining_chars <= 0:
            break
        path, size_bytes, mtime_ns, ino = by_id[sid]
        rec = _read_skill_record(sid, path, size_bytes, include_body=True, mtime_ns=mtime_ns, ino=ino)
        if rec is None:
            continue
        body = _truncate_text(rec.get("body", ""), remaining_chars)
        remaining_chars -= len(body)
        rec["body"] = body
        rec["match_reason"] = reason
        results.append(rec)

    return results


def format_skills_catalog(skills: Sequence[Dict[str, Any]]) -> str:
    """Render a compact one-line-per-skill catalog for prompt or UI display."""
    if not skills:
        return ""
    lines: List[str] = []
    for s in skills:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "").strip()
        if not sid:
            continue
        name = str(s.get("name") or sid).strip()
        desc = str(s.get("description") or "").strip()
        triggers = [str(t).strip() for t in (s.get("triggers") or []) if str(t).strip()]
        head = f"- ${sid}" + (f" ({name})" if name and name.lower() != sid.lower() else "")
        if desc:
            head += f": {desc}"
        if triggers:
            head += f" [triggers: {', '.join(triggers)}]"
        lines.append(head)
    return "\n".join(lines)


def format_active_skills(matched: Sequence[Dict[str, Any]], max_chars: int = 4000) -> str:
    """Format matched skills into a compact block strictly bounded by `max_chars`."""
    max_chars = int(max_chars)
    if not matched or max_chars <= 0:
        return ""
    blocks: List[str] = []
    used = 0
    for s in matched:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("id") or "").strip()
        name = str(s.get("name") or sid or "Skill").strip()
        desc = str(s.get("description") or "").strip()
        body = str(s.get("body") or "").strip()
        header = f"### Skill: {name}" + (f" (${sid})" if sid else "")
        parts = [header]
        if desc:
            parts.append(desc)
        if body:
            parts.append(body)
        block = "\n".join(parts)

        sep_len = 2 if blocks else 0
        budget = max_chars - used - sep_len
        if budget <= 0:
            break
        if len(block) > budget:
            block = _truncate_text(block, budget)
        if block:
            blocks.append(block)
            used += sep_len + len(block)
    return "\n\n".join(blocks)
