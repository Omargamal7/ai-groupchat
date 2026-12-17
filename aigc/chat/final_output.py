"""Save a seat's final section to a file exactly as written, and diff it against an earlier draft.

No AI call and no retyping: the file holds the characters the final seat put in its reply, so a model
copying the text into a file cannot drop or change a mark. The word-level diff against the draft shows
every change the final seat made while copying, listed or not.
"""
import difflib
import re
import unicodedata
from pathlib import Path

from aigc import config

_HEADER_RE = re.compile(r"^\s*(?:[#>*_`]+\s*)?=+\s*([A-Za-z][A-Za-z ]{0,38}?)\s*=+(?:\s*[*_`]+)?\s*$")
_LABEL_RE = re.compile(r"^\s*L\d{1,4}\s*[:：]\s?")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_SECTION_NAME_RE = re.compile(r"[^A-Za-z ]+")
_UNSAFE_NAME_RE = re.compile(r"[^\w .-]+")
_NEXT_RE = re.compile(r"^\s*(?:[*_`>#-]+\s*)?NEXT\s*:\s*(?:[*_`]+\s*)?(DONE|ANOTHER\s+ROUND)\b", re.I | re.M)
MAX_CHANGES_SHOWN = 8
MAX_EXTRA_ROUNDS = 3


def _section_name(raw) -> str:
    return _SECTION_NAME_RE.sub("", str(raw or "")).strip().upper()[:40]


def _agent_id(raw) -> str:
    aid = str(raw or "").strip()
    return aid if (config.is_native_agent(aid) or config.is_optional_agent(aid)) else ""


def clean_save_final(raw) -> dict:
    """Validated `save_final` settings from a preset or a saved panel, or {} when unusable."""
    if not isinstance(raw, dict):
        return {}
    seat, section = _agent_id(raw.get("seat")), _section_name(raw.get("section"))
    if not seat or not section:
        return {}
    out = {"seat": seat, "section": section, "dir": (str(raw.get("dir") or "").strip() or "~/Downloads")[:200]}
    draft_seat, draft_section = _agent_id(raw.get("draft_seat")), _section_name(raw.get("draft_section"))
    if draft_seat and draft_section:
        out["draft_seat"], out["draft_section"] = draft_seat, draft_section
    return out


def clean_repeat_until(raw) -> dict:
    """Validated `repeat_until` settings: whose `NEXT:` line decides on another round, and the extra-round cap."""
    if not isinstance(raw, dict):
        return {}
    seat = _agent_id(raw.get("seat"))
    try:
        cap = int(raw.get("max_extra_rounds") or 0)
    except (TypeError, ValueError):
        cap = 0
    cap = max(0, min(cap, MAX_EXTRA_ROUNDS))
    return {"seat": seat, "max_extra_rounds": cap} if (seat and cap) else {}


def parse_next(text) -> str:
    """'ANOTHER ROUND' or 'DONE' from the reply's last `NEXT:` line, or '' when it has none."""
    found = _NEXT_RE.findall(str(text or ""))
    if not found:
        return ""
    return "ANOTHER ROUND" if found[-1].upper().startswith("ANOTHER") else "DONE"


def extract_section(text, name):
    """Lines of the `=== NAME ===` section up to the next `=== HEADER ===` line, code fences dropped and
    blank edge lines trimmed. None when the reply has no such section or it is empty."""
    want = _section_name(name)
    out, found, inside = [], False, False
    for line in str(text or "").splitlines():
        m = _HEADER_RE.match(line)
        if m:
            if inside:
                break
            inside = m.group(1).strip().upper() == want
            found = found or inside
            continue
        if inside and _NEXT_RE.match(line):
            break                                  # a NEXT: decision line is never part of the text
        if inside and not _FENCE_RE.match(line):
            out.append(line.rstrip())
    while out and not out[0].strip():
        out.pop(0)
    while out and not out[-1].strip():
        out.pop()
    return out if (found and out) else None


def strip_line_labels(lines):
    """Drop the `L1:` / `L12:` working labels the pipeline uses to refer to lines."""
    return [_LABEL_RE.sub("", line, count=1) for line in lines]


def _nfc(s):
    return unicodedata.normalize("NFC", s)


def line_changes(draft_lines, final_lines):
    """Readable word-level changes from the draft to the final text, numbered by final line (Unicode NFC
    compared, so a different storage order of the same marks is not reported as a change)."""
    a, b = [_nfc(x) for x in draft_lines], [_nfc(x) for x in final_lines]
    changes = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        pairs = min(i2 - i1, j2 - j1) if tag == "replace" else 0
        for k in range(pairs):
            wa, wb = a[i1 + k].split(), b[j1 + k].split()
            for t2, x1, x2, y1, y2 in difflib.SequenceMatcher(None, wa, wb, autojunk=False).get_opcodes():
                if t2 != "equal":
                    changes.append(f"L{j1 + k + 1}: {' '.join(wa[x1:x2]) or '∅'} → {' '.join(wb[y1:y2]) or '∅'}")
        for k in range(j1 + pairs, j2):
            changes.append(f"L{k + 1}: added line")
        for k in range(i1 + pairs, i2):
            changes.append(f"L{j1 + 1}: draft line {k + 1} dropped")
    return changes


def safe_stem(name, fallback="transcription") -> str:
    stem = Path(str(name or "")).stem if name else ""
    stem = _UNSAFE_NAME_RE.sub("-", stem).strip(" .-")[:80]
    return stem or fallback


def save_lines(folder, stem, lines):
    """Write `lines` to folder/stem.md without overwriting a different file (stem-2.md, stem-3.md, ...).
    Returns (path, written); written is False when an identical file is already there."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    body = "\n".join(lines) + "\n"
    for n in range(1, 100):
        path = folder / (f"{stem}.md" if n == 1 else f"{stem}-{n}.md")
        if path.exists():
            try:
                if path.read_text("utf-8") == body:
                    return path, False
            except (OSError, UnicodeError):
                pass
            continue
        config.atomic_write_text(path, body)
        return path, True
    raise OSError(f"no free file name for {stem}.md in {folder}")


AR_AUDITOR = "seat-gemini-ar-auditor"
AR_JUDGE = "seat-claude-ar-judge"
AR_SCRIBE = "seat-gpt-ar-scribe"


def audit_ready(messages):
    """Require a successful audit after the latest draft, within this page and round."""
    audited = False
    for m in reversed(messages):
        role = m.get("role")
        if role in ("user", AR_JUDGE):
            break
        if role not in (AR_AUDITOR, AR_SCRIBE):
            continue
        if audited and role == AR_AUDITOR:
            continue  # the newer successful retry supersedes this attempt
        if m.get("kind") != "msg" or (m.get("meta") or {}).get("stopped"):
            return False
        text = m.get("text") or ""
        if role == AR_SCRIBE:
            return audited and bool(extract_section(text, "DRAFT"))
        if not audited:
            if "IMAGE NOT OPENED" in text.upper() or not extract_section(text, "CORRECTIONS"):
                return False
            audited = True
    return False
