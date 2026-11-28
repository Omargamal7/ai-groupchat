"""Suggested memory.md notes distilled from verification history. Nothing is written without the user's OK.

experience.jsonl rows hold no text, so the finding text comes from the traces/ file each row points to.
Proposals are recomputed on every read and never stored; only the user's decisions are kept (in
memory_decisions.json, 0o600), so a dismissed suggestion is not offered again. Deterministic: no model calls.

Kinds (each needs evidence beyond the reviewer's own say-so):
  verified_fix      the kernel corrected a draft and the fix passed independent re-review and the checks
  confirmed_issue   the same blocking finding in >= MIN_RECURRING_TRACES reviews, one marked helpful, none unhelpful
  rejected_pattern  the same blocking finding in >= MIN_RECURRING_TRACES reviews the user marked unhelpful
"""

import hashlib
import json
import os
import re
import tempfile
import threading
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple

from aigc import config
from aigc.evaluation.sources import chronological, read_experience, read_traces
from aigc.intelligence.memory.shared import read_memory

MIN_RECURRING_TRACES = 2   # distinct reviews a finding must appear in before it counts as recurring
CLUSTER_JACCARD = 0.5      # word-set similarity at which two findings count as the same issue
COVERED_FRACTION = 0.8     # share of a finding's words on one memory.md line that means it is already there
MIN_TOKENS = 2             # findings with fewer distinctive words are too vague to cluster
MAX_NOTE_CHARS = 300
MAX_PROPOSALS = 20
MAX_DECISIONS = 500
LEARNED_HEAD = "### Learned"   # a sub-heading inside ALWAYS; split_memory() treats it as plain content

KIND_ORDER = ("verified_fix", "confirmed_issue", "rejected_pattern")
_REP_LABELS = {"verified_fix": "verified", "confirmed_issue": "up", "rejected_pattern": "down"}
_STOP = frozenset(
    "and are but can could does for from has have into its may might must not should than that the then there "
    "these this those too was were what when where which while will with would you your".split()
)
_WORD_RE = re.compile(r"\w+")
_LINK_RE = re.compile(r"(?i)\b(?:https?://|www\.)\S+")
_OVERRIDE_RE = re.compile(
    r"(?i)\b(?:ignore|disregard|override|forget)\b[^.]{0,40}\b(?:instructions?|rules?|prompts?|guidelines?)\b"
)

_LOCK = threading.Lock()


def _tokens(text: Any) -> FrozenSet[str]:
    return frozenset(
        w for w in _WORD_RE.findall(str(text or "").casefold())
        if len(w) > 2 and w not in _STOP and not w.isdigit() and w.strip("_")
    )


def _jaccard(a: FrozenSet[str], b: FrozenSet[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def _one_line(text: Any, limit: int) -> str:
    s = " ".join(str(text or "").split())
    if len(s) <= limit:
        return s
    cut = s[: limit - 1]
    sp = cut.rfind(" ")
    if sp > limit // 2:
        cut = cut[:sp]
    return cut.rstrip(" ,;:.") + "…"


def _sentence(text: Any, limit: int) -> str:
    s = _one_line(text, limit)
    if s and s[-1] not in ".!?…":
        s += "."
    return s[:1].upper() + s[1:]


def sanitize_note(text: Any) -> str:
    """One plain line: no control/format characters, no leading heading, list or quote markers, length-capped.

    Raises ValueError when nothing is left or the note is too long.
    """
    s = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in str(text or ""))
    s = " ".join(s.split())
    prev = None
    while s != prev:
        prev = s
        s = re.sub(r"^(?:#+|>+|[-*+](?=\s|$))\s*", "", s)
    if not s:
        raise ValueError("The note is empty.")
    if len(s) > MAX_NOTE_CHARS:
        raise ValueError(f"Keep a note under {MAX_NOTE_CHARS} characters (this one has {len(s)}).")
    return s


def insert_note(memory_text: str, note: str) -> str:
    """memory_text with `- note` added under LEARNED_HEAD at the end of the ALWAYS section.

    Section rules mirror split_memory(): only lines that are exactly `## ALWAYS` / `## KIDS` switch sections,
    and lines before any heading count as ALWAYS. So the note goes before the next switch line after the
    first `## ALWAYS`, or before the first switch line when there is no ALWAYS heading.
    """
    lines = (memory_text or "").splitlines()
    heads = (config.MEM_ALWAYS_HEAD, config.MEM_KIDS_HEAD)
    switch = [i for i, ln in enumerate(lines) if ln.strip().upper() in heads]
    always = [i for i in switch if lines[i].strip().upper() == config.MEM_ALWAYS_HEAD]
    start = always[0] + 1 if always else 0
    end = next((i for i in switch if i >= start), len(lines))
    bullet = "- " + note
    learned = next((i for i in range(start, end) if lines[i].strip().lower() == LEARNED_HEAD.lower()), None)
    if learned is not None:
        pos = learned + 1
        while pos < end and lines[pos].lstrip().startswith("- "):
            pos += 1
        lines[pos:pos] = [bullet]
    else:
        pos = end
        while pos > start and not lines[pos - 1].strip():
            pos -= 1
        block = ([""] if pos > 0 and lines[pos - 1].strip() else []) + [LEARNED_HEAD, bullet]
        if pos < len(lines) and lines[pos].strip():
            block.append("")
        lines[pos:pos] = block
    return "\n".join(lines) + "\n"


def _flags(text: str) -> List[str]:
    out = []
    if _LINK_RE.search(text):
        out.append("contains a link")
    if _OVERRIDE_RE.search(text):
        out.append("tells the AIs to ignore or override instructions")
    return out


def _run_label(row: Dict[str, Any]) -> Optional[str]:
    """What a run says about its first-round findings: verified, up, down, unrated, or None (nothing clear)."""
    fb = str(row.get("user_feedback") or "").strip().lower()
    if row.get("corrected"):
        if (row.get("status") == "delivered" and row.get("final_verdict") == "approve"
                and row.get("deterministic_passed") and fb != "down"):
            return "verified"
        return None   # the fix didn't hold, or a 👎 on a corrected result doesn't say which part was unhelpful
    if fb in ("up", "down"):
        return fb
    return "unrated"


def _occurrences(rows: Sequence[Dict[str, Any]], traces: Dict[str, Dict[str, Any]], stats: Dict[str, Any]):
    occ: List[Dict[str, Any]] = []
    seen = set()
    for row in chronological(list(rows)):
        tid = str(row.get("trace_id") or "")
        if not tid or tid in seen:
            continue
        seen.add(tid)
        stats["runs"] += 1
        tr = traces.get(tid)
        if tr is None:
            stats["missing_traces"] += 1   # TraceStore keeps only the newest traces; experience rows outlive them
            continue
        label = _run_label(row)
        verdicts = [v for v in (tr.get("verdicts") or []) if isinstance(v, dict)]
        if label is None or not verdicts or verdicts[0].get("verdict") == "approve":
            continue
        for f in verdicts[0].get("findings") or []:
            if not isinstance(f, dict) or f.get("severity") != "blocking":
                continue
            issue = _one_line(f.get("issue"), 600)
            toks = _tokens(issue)
            if len(toks) < MIN_TOKENS:
                continue
            occ.append({
                "trace_id": tid,
                "ts": str(row.get("ts") or ""),
                "category": str(row.get("category") or "general"),
                "label": label,
                "issue": issue,
                "fix": _one_line(f.get("fix"), 600),
                "tokens": toks,
            })
    stats["findings"] = len(occ)
    return occ


def _clusters(occ: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Greedy, order-stable grouping on the issue's words (never the location, which is specific to a draft)."""
    clusters: List[Dict[str, Any]] = []
    for o in occ:
        for c in clusters:
            if _jaccard(o["tokens"], c["seed"]) >= CLUSTER_JACCARD:
                c["members"].append(o)
                break
        else:
            clusters.append({"seed": o["tokens"], "members": [o]})
    return clusters


def _classify(members: Sequence[Dict[str, Any]]) -> Tuple[Optional[str], Dict[str, int]]:
    by_trace = {m["trace_id"]: m["label"] for m in members}
    labels = list(by_trace.values())
    counts = {k: labels.count(k) for k in ("verified", "up", "down", "unrated")}
    counts["reviews"] = len(by_trace)
    if counts["verified"] and not counts["down"]:
        return "verified_fix", counts
    if counts["reviews"] >= MIN_RECURRING_TRACES and counts["up"] and not counts["down"]:
        return "confirmed_issue", counts
    if counts["down"] >= MIN_RECURRING_TRACES and not counts["up"] and not counts["verified"]:
        return "rejected_pattern", counts
    return None, counts


def _suggest(kind: str, rep: Dict[str, Any]) -> str:
    if kind == "rejected_pattern":
        return sanitize_note("Not treated as a problem here: " + _sentence(rep["issue"], 200))
    note = "Known pitfall: " + _sentence(rep["issue"], 140)
    if rep["fix"]:
        note += " Fix: " + _sentence(rep["fix"], 130)
    return sanitize_note(note)


def distill(
    rows: Sequence[Dict[str, Any]],
    traces: Dict[str, Dict[str, Any]],
    memory_text: str = "",
    decisions: Sequence[Dict[str, Any]] = (),
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Pure core: (proposals, stats). Proposals keep their cluster words under `_seed` for decide()."""
    stats: Dict[str, Any] = {"runs": 0, "missing_traces": 0, "findings": 0, "clusters": 0,
                             "already_decided": 0, "already_in_memory": 0}
    clusters = _clusters(_occurrences(rows, traces, stats))
    stats["clusters"] = len(clusters)
    decided = [frozenset(d["tokens"]) for d in decisions if d.get("tokens")]
    mem_lines = [_tokens(ln) for ln in (memory_text or "").splitlines() if ln.strip()]

    out: List[Dict[str, Any]] = []
    for c in clusters:
        kind, counts = _classify(c["members"])
        if kind is None:
            continue
        if any(_jaccard(m["tokens"], d) >= CLUSTER_JACCARD for m in c["members"] for d in decided):
            stats["already_decided"] += 1
            continue
        rep = [m for m in c["members"] if m["label"] == _REP_LABELS[kind]][-1]
        if any(len(rep["tokens"] & lt) >= COVERED_FRACTION * len(rep["tokens"]) for lt in mem_lines):
            stats["already_in_memory"] += 1
            continue
        text = _suggest(kind, rep)
        trace_ids = sorted({m["trace_id"] for m in c["members"]})
        out.append({
            "id": hashlib.sha256((kind + "|" + " ".join(sorted(c["seed"]))).encode("utf-8")).hexdigest()[:12],
            "kind": kind,
            "text": text,
            "issue": rep["issue"],
            "fix": rep["fix"],
            "category": rep["category"],
            "flags": _flags(text),
            "evidence": {
                "reviews": counts["reviews"],
                "fixed_and_reapproved": counts["verified"],
                "helpful": counts["up"],
                "unhelpful": counts["down"],
                "unrated": counts["unrated"],
                "last_seen": max(m["ts"] for m in c["members"]),
                "trace_ids": trace_ids[-10:],
            },
            "_seed": c["seed"],
        })
    out.sort(key=lambda p: p["evidence"]["last_seen"], reverse=True)
    out.sort(key=lambda p: (KIND_ORDER.index(p["kind"]), -p["evidence"]["reviews"]))   # stable: newest first in ties
    stats["proposals"] = len(out)
    return out[:MAX_PROPOSALS], stats


def load_decisions(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Recorded accept/reject decisions; a missing or malformed file reads as none. Never creates anything."""
    p = Path(path or config.MEMORY_DECISIONS_PATH)
    try:
        if p.is_symlink() or not p.is_file():
            return []
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    items = data.get("decisions") if isinstance(data, dict) else None
    return [d for d in (items or []) if isinstance(d, dict) and isinstance(d.get("tokens"), list)]


def _compute() -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    rows, _ = read_experience(config.EXPERIENCE_PATH)
    traces, _ = read_traces(config.TRACES_DIR)
    return distill(rows, traces, read_memory(), load_decisions())


def _public(p: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in p.items() if not k.startswith("_")}


def list_proposals() -> Dict[str, Any]:
    """Pending suggestions for the UI. Read-only: creates, chmods and writes nothing."""
    props, stats = _compute()
    return {"proposals": [_public(p) for p in props], "stats": stats, "max_note_chars": MAX_NOTE_CHARS}


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-mem-", suffix=".md")   # mkstemp: 0o600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _record(p: Dict[str, Any], decision: str) -> None:
    items = load_decisions()
    items.append({
        "id": p["id"],
        "kind": p["kind"],
        "decision": decision,
        "tokens": sorted(p["_seed"]),
        "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    config.atomic_write_json(config.MEMORY_DECISIONS_PATH, {"version": 1, "decisions": items[-MAX_DECISIONS:]})


def decide(proposal_id: str, action: str, text: Optional[str] = None) -> Dict[str, Any]:
    """Accept (optionally with edited text) or reject one pending suggestion.

    Raises LookupError when the id is no longer pending and ValueError for a bad action or note, or when the
    note would push memory.md over MEMORY_MAX (memory.md is then left untouched).
    """
    if action not in ("accept", "reject"):
        raise ValueError("action must be 'accept' or 'reject'")
    with _LOCK:
        found = next((p for p in _compute()[0] if p["id"] == proposal_id), None)
        if found is None:
            raise LookupError("That suggestion is no longer available. Reload the list.")
        if action == "reject":
            _record(found, "rejected")
            return {"ok": True, "id": proposal_id, "action": "reject"}
        note = sanitize_note(found["text"] if text is None else text)
        updated = insert_note(read_memory(), note)
        if len(updated) > config.MEMORY_MAX:
            raise ValueError(f"Memory would go over {config.MEMORY_MAX} characters. Shorten it first.")
        _atomic_write_text(config.MEMORY_PATH, updated)
        _record(found, "accepted")
        return {"ok": True, "id": proposal_id, "action": "accept", "note": note, "text": updated}
