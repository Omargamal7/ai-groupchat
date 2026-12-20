"""Group chat application state, turn orchestration, retries, blind tests, and memos."""

import copy
import hmac
import inspect
import json
import math
import os
import queue
import random
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aigc import config
from aigc.adapters import catalog
from aigc.adapters.registry import AgentRegistry, FREE_ROLES
from aigc.adapters.runner import QuietDraft, Runner, quick_run, resolve_bin, tail, write_support_files
from aigc.chat import final_output
from aigc.chat.team import clean_team, is_board_checkpoint, resume_team_board, run_team, validate_team
from aigc.chat.memo_policy import MemoBackoffTracker, is_effort_rejected_error
from aigc.chat.prompts import _hist_block, build_prompt, is_pass, memo_backlog, memo_prompt, parse_targets
from aigc.execution.workspaces import WorktreeError, WorktreeManager, diff_snapshots, files_note, snapshot_dir
from aigc.intelligence.skills import format_active_skills, list_skills, match_skills
from aigc.storage.blindtests import setting_label
from aigc.storage.chats import Chat, delete_chat, extract_chat_artifacts, list_chats
from aigc.storage.uploads import chat_upload_dir, extract_pdf_text, sniff

_THREAD_CHANGED = "Another thread was opened in the meantime, so this wasn't sent. Check the thread and send it again."
_DISPATCH_MODES = ("all", "leader")
_ACCESS_MODES = ("read_only", "approve_writes", "full")
_OPT_MENTION_RE = re.compile(r"(?<![\w@])@((?:acp|rpc|seat)-[a-z0-9._-]*[a-z0-9_-])(?![\w-])", re.I)
_DELEGATE_LINE_RE = re.compile(r"(?:^|\[\s*)delegate(?:\s+to)?\s*:\s*([^\n\]]+)", re.I | re.M)
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_STALE_SESSION_RE = re.compile(
    r"(?:"
    r"(?:session|conversation|thread)[^.\n]{0,60}(?:not found|does not exist|doesn't exist|expired|invalid|stale|unknown|missing|closed|deleted)"
    r"|(?:not found|no such|invalid|unknown|stale|expired|missing|could not find|cannot find|no conversation found)[^.\n]{0,60}(?:session|conversation|thread)"
    r"|(?:cannot|can't|unable to|failed to)\s+resume"
    r"|resume\s+(?:failed|error|invalid)"
    r")",
    re.I,
)


def _extract_session_id(raw) -> str:
    if isinstance(raw, dict):
        raw = raw.get("id")
    sid = str(raw or "").strip()
    return sid if sid and _SAFE_SESSION_ID_RE.fullmatch(sid) else ""


def _is_stale_session_error(err: str) -> bool:
    return bool(err and _STALE_SESSION_RE.search(str(err)))


def _spans_overlap(a: Tuple[int, int], b: Tuple[int, int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def _parse_leader_delegations(text: str, eligible: List[str], agent_meta: Dict[str, Any]) -> List[str]:
    """Extract delegated peer agent IDs from a leader's reply in mention order.

    Supports explicit `@<agent>` mentions (native aliases, `@all`/`@everyone`,
    custom `seat-*`/`acp-*`/`rpc-*` IDs, and custom seat display names) as well as
    explicit `DELEGATE: ...` directives. Ignores emails, self-mentions, and disabled peers.
    """
    if not text or not eligible:
        return []
    eligible_set = set(eligible)
    hits: List[Tuple[int, str]] = []
    occupied: List[Tuple[int, int]] = []

    # Build display-name / ID match candidates (longest first so "@GPT Architect" beats "@GPT").
    name_variants: List[Tuple[str, str]] = []
    name_lookup: Dict[str, str] = {}
    for aid in eligible:
        name_lookup[aid.lower()] = aid
        if config.is_seat_agent(aid) or config.is_optional_agent(aid):
            name_variants.append((aid, aid))
        raw_name = str((agent_meta.get(aid) or {}).get("name") or "").strip()
        if raw_name:
            forms = {raw_name}
            if re.search(r"\s", raw_name):
                forms.add(re.sub(r"\s+", "-", raw_name))
                forms.add(re.sub(r"\s+", "_", raw_name))
            for form in forms:
                low = form.lower()
                if low not in name_lookup:
                    name_lookup[low] = aid
                # Avoid matching plain native aliases here before checking longer names;
                # native aliases are also handled below, while longer custom names win first.
                if low not in config.MENTION_ALIASES or low != aid.lower():
                    name_variants.append((form, aid))
    name_variants.sort(key=lambda pair: len(pair[0]), reverse=True)

    for variant, aid in name_variants:
        pat = re.compile(r"(?<![\w@])@" + re.escape(variant) + r"(?![\w-])", re.I)
        for m in pat.finditer(text):
            sp = m.span()
            if any(_spans_overlap(sp, occ) for occ in occupied):
                continue
            occupied.append(sp)
            hits.append((sp[0], aid))

    for m in config.MENTION_RE.finditer(text):
        sp = m.span()
        if any(_spans_overlap(sp, occ) for occ in occupied):
            continue
        target = config.MENTION_ALIASES[m.group(1).lower()]
        if target == "all":
            occupied.append(sp)
            hits.append((sp[0], "__all__"))
        elif target in eligible_set:
            occupied.append(sp)
            hits.append((sp[0], target))

    for m in _OPT_MENTION_RE.finditer(text):
        sp = m.span()
        if any(_spans_overlap(sp, occ) for occ in occupied):
            continue
        aid = m.group(1).lower()
        if aid in eligible_set:
            occupied.append(sp)
            hits.append((sp[0], aid))

    def _resolve_delegate_token(raw_tok: str) -> Optional[str]:
        tok = re.sub(r"^@+", "", raw_tok.strip()).strip(" .!?:;()[]{}\"'`").lower()
        if not tok:
            return None
        if tok in ("all", "everyone"):
            return "__all__"
        if tok in eligible_set:
            return tok
        if tok in name_lookup:
            return name_lookup[tok]
        alias = config.MENTION_ALIASES.get(tok)
        if alias == "all":
            return "__all__"
        if alias and alias in eligible_set:
            return alias
        return None

    for m in _DELEGATE_LINE_RE.finditer(text):
        rhs = m.group(1)
        base_pos = m.start(1)
        # Whole display names / IDs first (longest first): seat names may contain spaces, brackets or "and",
        # which the token split below would break ("Arabic Copyist (Astra 6.3)", "UX and Accessibility QA").
        low_rhs = rhs.lower()
        masked = list(rhs)
        for variant, aid in name_variants:
            v = variant.lower()
            pos = low_rhs.find(v)
            while pos >= 0:
                end = pos + len(v)
                left_ok = pos == 0 or not (rhs[pos - 1].isalnum() or rhs[pos - 1] in "_-")
                right_ok = end >= len(rhs) or not (rhs[end].isalnum() or rhs[end] in "_-")
                if left_ok and right_ok and "\0" not in masked[pos:end]:
                    hits.append((base_pos + pos, aid))
                    masked[pos:end] = ["\0"] * (end - pos)
                pos = low_rhs.find(v, pos + 1)
        rest = "".join(masked)
        cursor = 0
        for part in re.split(r"[,;|]+|\band\b", rest, flags=re.I):
            idx = rest.find(part, cursor)
            if idx < 0:
                idx = cursor
            cursor = idx + len(part)
            if not part.replace("\0", "").strip(" @.!?:;()[]{}\"'`"):
                continue
            resolved = _resolve_delegate_token(part)
            if resolved:
                hits.append((base_pos + idx, resolved))
                continue
            for wm in re.finditer(r"@?[\w.-]+", part):
                w_res = _resolve_delegate_token(wm.group(0))
                if w_res:
                    hits.append((base_pos + idx + wm.start(), w_res))

    hits.sort(key=lambda item: item[0])
    out: List[str] = []
    for _pos, target in hits:
        if target == "__all__":
            for a in eligible:
                if a not in out:
                    out.append(a)
        elif target in eligible_set and target not in out:
            out.append(target)
    return out


class Draft:
    """Live text/status/thinking/steps of one AI's reply while it streams."""

    def __init__(self, app, aid):
        self.app, self.aid, self.text = app, aid, ""
        self.thinking = ""
        self.steps = []
        self._last_emit = 0.0

    def _set(self, **kw):
        updated = False
        with self.app.state_lock:
            d = self.app.drafts.get(self.aid)
            if d is not None:
                d.update(kw)
                updated = True
        if updated:
            now = time.monotonic()
            if "status" in kw or "steps" in kw or (now - self._last_emit) >= 0.15:
                self._last_emit = now
                self.app.publish_event("activity", {"aid": self.aid, "status": kw.get("status", "")})

    def append(self, t):
        self.text += t
        self._set(text=self.text, status="")

    def replace(self, t):
        self.text = t
        self._set(text=t, status="")

    def status(self, s):
        self._set(status=s)

    def think(self, t):
        if not t:
            return
        self.thinking = (self.thinking + str(t))[-16000:]
        self._set(thinking=self.thinking)

    def step(self, label, detail="", state="running"):
        lbl = str(label or "").strip()[:120]
        if not lbl:
            return
        det = str(detail or "").strip()[:600]
        st = state if state in ("running", "done", "failed") else "running"
        if self.steps and self.steps[-1]["label"] == lbl and self.steps[-1]["state"] == "running" and (
            st in ("done", "failed") or (st == "running" and det and not self.steps[-1]["detail"])
        ):
            self.steps[-1] = {"label": lbl, "detail": det or self.steps[-1]["detail"], "state": st, "ts": time.time()}
        else:
            self.steps.append({"label": lbl, "detail": det, "state": st, "ts": time.time()})
            if len(self.steps) > 60:
                self.steps = self.steps[-60:]
        self._set(status=lbl if st == "running" else "", steps=list(self.steps))


class App:
    @staticmethod
    def _peek_extra_cfg() -> Dict[str, Any]:
        """Read app-level opt-in settings persisted in config.json outside DEFAULT_CONFIG."""
        if not config.CONFIG_PATH.exists():
            return {}
        try:
            saved = json.loads(config.CONFIG_PATH.read_bytes())
        except (OSError, ValueError, TypeError, UnicodeError):
            return {}
        if not isinstance(saved, dict):
            return {}
        out: Dict[str, Any] = {}
        if saved.get("dispatch_mode") in _DISPATCH_MODES:
            out["dispatch_mode"] = saved["dispatch_mode"]
        if "cli_resume" in saved:
            out["cli_resume"] = bool(saved["cli_resume"])
        if saved.get("access_mode") in _ACCESS_MODES:
            out["access_mode"] = saved["access_mode"]
        return out

    @staticmethod
    def _copy_panel_extras(dst: Any, src: Any) -> Any:
        """Preserve extra panel keys stripped by config.clean_panel (dispatch_mode, cli_resume, access_mode)."""
        if not isinstance(dst, dict) or not isinstance(src, dict):
            return dst
        if src.get("dispatch_mode") in _DISPATCH_MODES:
            dst["dispatch_mode"] = src["dispatch_mode"]
        if "cli_resume" in src and src["cli_resume"] is not None:
            dst["cli_resume"] = bool(src["cli_resume"])
        am = src.get("access_mode")
        if am in _ACCESS_MODES:
            dst["access_mode"] = am
        if src.get("speak_order") == "participants":
            dst["speak_order"] = "participants"
        sf = final_output.clean_save_final(src.get("save_final"))
        if sf:
            dst["save_final"] = sf
        ru = final_output.clean_repeat_until(src.get("repeat_until"))
        if ru:
            dst["repeat_until"] = ru
        return dst

    @staticmethod
    def _peek_chat_panel_extras(chat) -> None:
        """Restore per-chat panel settings (dispatch_mode, cli_resume, access_mode) stripped by config.clean_panel on Chat.load."""
        if not isinstance(getattr(chat, "panel", None), dict):
            return
        if ("dispatch_mode" in chat.panel and "cli_resume" in chat.panel and "access_mode" in chat.panel
                and "speak_order" in chat.panel and "save_final" in chat.panel and "repeat_until" in chat.panel):
            return
        try:
            if not chat.path.exists():
                return
            saved = json.loads(chat.path.read_bytes())
        except (OSError, ValueError, TypeError, UnicodeError):
            return
        raw_panel = saved.get("panel") if isinstance(saved, dict) else None
        if not isinstance(raw_panel, dict):
            return
        if "dispatch_mode" not in chat.panel and raw_panel.get("dispatch_mode") in _DISPATCH_MODES:
            chat.panel["dispatch_mode"] = raw_panel["dispatch_mode"]
        if "cli_resume" not in chat.panel and "cli_resume" in raw_panel and raw_panel["cli_resume"] is not None:
            chat.panel["cli_resume"] = bool(raw_panel["cli_resume"])
        if "speak_order" not in chat.panel and raw_panel.get("speak_order") == "participants":
            chat.panel["speak_order"] = "participants"
        if "save_final" not in chat.panel:
            sf = final_output.clean_save_final(raw_panel.get("save_final"))
            if sf:
                chat.panel["save_final"] = sf
        if "repeat_until" not in chat.panel:
            ru = final_output.clean_repeat_until(raw_panel.get("repeat_until"))
            if ru:
                chat.panel["repeat_until"] = ru
        if "access_mode" not in chat.panel and raw_panel.get("access_mode") in _ACCESS_MODES:
            raw_am = raw_panel["access_mode"]
            if raw_am == "full" and chat.panel.get("full"):
                chat.panel["access_mode"] = "full"
            elif raw_am == "approve_writes" and not chat.panel.get("full"):
                chat.panel["access_mode"] = "approve_writes"
            else:
                chat.panel["access_mode"] = "full" if chat.panel.get("full") else "read_only"

    @staticmethod
    def _ensure_cli_sessions(chat) -> Dict[str, str]:
        """Ensure chat.cli_sessions exists, hydrated by exact aid from persisted message metadata."""
        sessions = getattr(chat, "cli_sessions", None)
        if isinstance(sessions, dict):
            return sessions
        hydrated: Dict[str, str] = {}
        for m in getattr(chat, "messages", None) or ():
            if not isinstance(m, dict) or m.get("kind") not in ("msg", "summary"):
                continue
            role = str(m.get("role") or "").strip()
            if not role:
                continue
            sid = _extract_session_id((m.get("meta") or {}).get("cli_session"))
            if sid:
                hydrated[role] = sid
        chat.cli_sessions = hydrated
        return hydrated

    def _effective_dispatch_mode(self, chat) -> str:
        panel_dm = (getattr(chat, "panel", None) or {}).get("dispatch_mode")
        if panel_dm in _DISPATCH_MODES:
            return panel_dm
        cfg_dm = self.cfg.get("dispatch_mode", "all")
        return cfg_dm if cfg_dm in _DISPATCH_MODES else "all"

    def _effective_cli_resume(self, chat) -> bool:
        panel = getattr(chat, "panel", None) or {}
        if "cli_resume" in panel and panel["cli_resume"] is not None:
            return bool(panel["cli_resume"])
        return bool(self.cfg.get("cli_resume", False))

    @staticmethod
    def _effective_access(panel) -> str:
        """Resolve normalized access tier ('read_only' | 'approve_writes' | 'full') fail-closed."""
        p = getattr(panel, "panel", panel)
        if isinstance(p, dict):
            if p.get("full") is True:
                return "full"
            if str(p.get("access_mode") or "").strip().lower() == "approve_writes":
                return "approve_writes"
        return "read_only"

    def __init__(self):
        for d in (config.APP_DIR, config.CHATS_DIR, config.WORK_DIR, config.TMP_DIR, config.UPLOADS_DIR):
            d.mkdir(parents=True, exist_ok=True)
        write_support_files()
        extra_cfg = self._peek_extra_cfg()
        self.cfg = config.load_config()
        self.cfg["dispatch_mode"] = extra_cfg.get("dispatch_mode", "all")
        self.cfg["cli_resume"] = bool(extra_cfg.get("cli_resume", False))
        if extra_cfg.get("access_mode") in _ACCESS_MODES:
            am = extra_cfg["access_mode"]
            if am == "full" and not self.cfg.get("default_full"):
                am = "read_only"
            elif self.cfg.get("default_full"):
                am = "full"
            self.cfg["access_mode"] = am
        else:
            self.cfg["access_mode"] = "full" if self.cfg.get("default_full") else "read_only"
        self.agent_registry = AgentRegistry(config.APP_DIR / "agents.json")
        from aigc.core.budget import UsageStore
        from aigc.core.router import CooldownState
        self.cooldowns = CooldownState(path=config.COOLDOWNS_PATH)
        self.usage = UsageStore(path=config.USAGE_PATH)
        self.worktrees = WorktreeManager(worktrees_root=config.APP_DIR / "worktrees")
        self.runner = Runner()
        self.bg_runner = Runner()
        self.diff_review_cache = None   # background jobs (thread summaries); Stop doesn't touch them
        self.state_lock = threading.Lock()
        self.stats_lock = threading.Lock()
        self.verify_lock = threading.Lock()
        self._patch_lock = threading.Lock()
        self._event_lock = threading.Lock()
        self._event_subscribers: List[queue.Queue] = []
        self._events_closed = False
        self._state_ver = 0
        self.busy = False
        self.job = ""               # what a multi-step job is doing ("Round 2 of 5", "Summing up · Claude")
        self.memo_busy = False
        self.memo_backoff = MemoBackoffTracker()
        self.typing = []
        self.drafts = {}            # aid -> {"text", "status", "since"} while a reply streams
        self.pending_uploads = {}   # upload id -> attachment meta, until it is sent with a message
        self.queued_messages = []   # mid-turn user messages queued to inject between AI turns
        self.skipped_aids = set()   # agent IDs skipped during the active turn
        self.health = {}
        self.health_busy = False
        self.models = {}
        self.models_busy = False
        self.chat = Chat.load(self.cfg.get("current_chat") or "") or Chat()
        self.chat.recover_interrupted_retry()
        self.set_current(self.chat)

    # -- SSE pub/sub broker (thread-safe, bounded per-subscriber queues, never blocks callers)
    def subscribe_events(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=64)
        with self._event_lock:
            if self._events_closed:
                try:
                    q.put_nowait(None)
                except queue.Full:
                    pass
                return q
            self._event_subscribers.append(q)
        return q

    def unsubscribe_events(self, q: queue.Queue) -> None:
        with self._event_lock:
            try:
                self._event_subscribers.remove(q)
            except ValueError:
                pass

    def publish_event(self, event_type: str, payload: Optional[Dict[str, Any]] = None) -> None:
        etype = str(event_type or "state").strip() or "state"
        data = dict(payload) if isinstance(payload, dict) else {}
        item = (etype, data)
        with self._event_lock:
            if self._events_closed:
                return
            for q in list(self._event_subscribers):
                try:
                    q.put_nowait(item)
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(item)
                    except queue.Full:
                        pass

    def close_events(self) -> None:
        with self._event_lock:
            self._events_closed = True
            subs = list(self._event_subscribers)
            self._event_subscribers.clear()
            for q in subs:
                try:
                    q.put_nowait(None)
                except queue.Full:
                    try:
                        q.get_nowait()
                    except queue.Empty:
                        pass
                    try:
                        q.put_nowait(None)
                    except queue.Full:
                        pass

    def _bump_state(self, event_type: str = "state", payload: Optional[Dict[str, Any]] = None) -> int:
        with self._event_lock:
            self._state_ver += 1
            ver = self._state_ver
        data = dict(payload) if isinstance(payload, dict) else {}
        data.setdefault("ver", ver)
        self.publish_event(event_type, data)
        return ver

    def list_skills(self) -> List[Dict[str, Any]]:
        """Return compact metadata catalog of local progressive skills under config.SKILLS_DIR."""
        return list_skills(config.SKILLS_DIR)

    def _usage_identity(self, aid: str, model: str = "") -> Tuple[str, str]:
        base = config.base_cli(aid)
        if base:
            vendor = (config.AGENT_META.get(base, {}).get("company") or base).lower()
            return vendor, "subscription"
        prof = self.agent_registry.profiles.get(aid)
        if prof is not None:
            pool = (prof.pool or "subscription").lower()
            if pool in ("free", "openrouter"):
                vendor = "openrouter"
            elif pool == "deepseek":
                vendor = "deepseek"
            elif prof.family in config.AGENT_META:
                vendor = config.AGENT_META[prof.family]["company"].lower()
            elif "/" in (model or ""):
                vendor = model.split("/", 1)[0].lower()
            else:
                vendor = (prof.family or prof.transport or "acp").lower()
            return vendor, pool
        return "unknown", "unknown"

    def _record_usage(
        self,
        aid: str,
        *,
        chat_id: str = "",
        model: str = "",
        stage: str = "",
        kind: str = "",
        duration_ms: float = 0.0,
        prompt_chars: int = 0,
        response_chars: int = 0,
        ok: bool = True,
        error: str = "",
    ) -> None:
        """Record call telemetry without ever allowing telemetry failures to break inference."""
        try:
            vendor, billing_pool = self._usage_identity(aid, model=model)
            self.usage.record(
                aid=aid,
                chat_id=chat_id,
                vendor=vendor,
                model=model,
                billing_pool=billing_pool,
                stage=stage,
                kind=kind,
                duration_ms=duration_ms,
                prompt_chars=prompt_chars,
                response_chars=response_chars,
                ok=ok,
                error=error,
            )
        except Exception:
            pass

    def get_usage(self, window_hours: Optional[float] = 24.0, limit: int = 50) -> Dict[str, Any]:
        """Return aggregated usage summary and recent call telemetry events."""
        eff_window: Optional[float]
        if window_hours is None:
            eff_window = None
        else:
            try:
                w = float(window_hours)
            except (TypeError, ValueError):
                w = 24.0
            if not math.isfinite(w):
                w = 24.0
            eff_window = None if w <= 0.0 else min(8760.0, w)
        try:
            lim = max(0, min(500, int(limit)))
        except (TypeError, ValueError):
            lim = 50
        return {
            "summary": self.usage.summary(window_hours=eff_window),
            "recent": self.usage.recent(limit=lim),
        }

    def _seat_ids(self):
        return list((self.cfg.get("seats") or {}).keys())

    def _agent_meta(self):
        meta = dict(config.AGENT_META)
        for sid, s in (self.cfg.get("seats") or {}).items():
            base = s["base"]
            bm = config.AGENT_META[base]
            meta[sid] = {
                "name": s["name"],
                "company": bm["company"],
                "cli": bm["cli"],
                "via": bm["via"] + " · Seat",
                "base": base,
                "role": s.get("role") or "",
            }
        for p in self.agent_registry.profiles.values():
            if p.transport in ("acp", "rpc"):
                via = "Local RPC" if p.transport == "rpc" else "Local ACP"
                meta[p.id] = {
                    "name": p.name,
                    "company": p.family or "Local agent",
                    "cli": p.command[0],
                    "via": via,
                    "role": FREE_ROLES.get(p.id, ""),
                }
        return meta

    def _normalize_panel(self, panel):
        p = config.clean_panel(panel)
        if isinstance(panel, dict):
            self._copy_panel_extras(p, panel)
        if p.get("full"):
            p["access_mode"] = "full"
        elif p.get("access_mode") == "approve_writes":
            p["access_mode"] = "approve_writes"
            p["full"] = False
        else:
            p["access_mode"] = "read_only"
            p["full"] = False
        seats = self.cfg.get("seats") or {}
        ids = config.AGENT_IDS + list(seats.keys()) + self.agent_registry.chat_ids()
        p["order"] = [a for a in p["order"] if a in ids] + [a for a in ids if a not in p["order"]]
        agents = {}
        for a in ids:
            if a in p["agents"]:
                agents[a] = p["agents"][a]
            elif a in seats:
                s = seats[a]
                agents[a] = {"enabled": True, "model": s.get("model", ""), "effort": s.get("effort", ""),
                             "mode": s.get("mode", "normal"), "web": True, "full_web": False}
            else:
                agents[a] = {"enabled": False}
        p["agents"] = agents
        for a in self.agent_registry.chat_ids():
            p["agents"][a] = {"enabled": p["agents"][a].get("enabled") is True and not p["full"],
                              "model": self.agent_registry.approved[a], "effort": "", "mode": "normal",
                              "web": False, "full_web": False}
        if p.get("leader") and p["leader"] not in ids:
            p.pop("leader", None)
        if p.get("conversation_mode"):
            p["team"] = clean_team(p.get("team"), ids)
        return p

    def _team_family(self, aid):
        base = config.base_cli(aid)
        if base:
            return base
        return self.agent_registry.reviewer_family(aid)

    def _configure_conversation(self, panel, body):
        p = self._normalize_panel(panel)
        mode = body.get("conversation_mode")
        if mode not in ("direct", "team"):
            raise RuntimeError("Choose direct or orchestrated conversation.")
        ids = list(p["agents"])
        chosen = body.get("participants")
        if not isinstance(chosen, list) or not chosen or any(not isinstance(a,str) or a not in ids for a in chosen):
            raise RuntimeError("Choose at least one available participant.")
        p["conversation_mode"] = mode
        p["team"] = clean_team(body.get("team", p.get("team")), ids)
        for a in ids:
            p["agents"][a]["enabled"] = a in chosen
        if "leader" in body:
            leader = str(body.get("leader") or "").strip()
            if not leader:
                p.pop("leader", None)
            elif leader in chosen:
                p["leader"] = leader
            else:
                raise RuntimeError("Selected leader must be one of the enabled participants.")
        if p.get("leader") not in chosen:
            p.pop("leader", None)
        if "dispatch_mode" in body:
            dm = str(body.get("dispatch_mode") or "").strip().lower()
            if not dm:
                p.pop("dispatch_mode", None)
            elif dm in _DISPATCH_MODES:
                p["dispatch_mode"] = dm
            else:
                raise RuntimeError("dispatch_mode must be 'all' or 'leader'.")
        if "cli_resume" in body:
            if body.get("cli_resume") is None:
                p.pop("cli_resume", None)
            else:
                p["cli_resume"] = bool(body.get("cli_resume"))
        explicit_access = False
        if "access_mode" in body or "access" in body:
            raw_am = body.get("access_mode") if "access_mode" in body else body.get("access")
            am = str(raw_am or "").strip().lower()
            if am not in _ACCESS_MODES:
                raise ValueError("access_mode must be 'read_only', 'approve_writes', or 'full'.")
            p["access_mode"] = am
            p["full"] = (am == "full")
            explicit_access = True
        if mode == "team":
            try:
                validate_team(p["team"], chosen, self._team_family)
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
        if not explicit_access:
            self._apply_global_full_defaults(p, explicit=True)
        elif p["full"] and any(p["agents"][a].get("enabled") for a in self.agent_registry.chat_ids()):
            raise RuntimeError("Turn off ACP agents before enabling Full access.")
        return self._normalize_panel(p)

    def _apply_global_full_defaults(self, panel, explicit=False):
        has_acp = any(config.is_optional_agent(a) and (panel["agents"].get(a) or {}).get("enabled") for a in panel.get("agents", {}))
        def_full = bool(self.cfg.get("default_full", False)) and not has_acp
        def_web = bool(self.cfg.get("default_full_web", False))
        cfg_access = str(self.cfg.get("access_mode") or "").strip().lower()
        if def_full:
            panel["full"] = True
            panel["access_mode"] = "full"
        elif explicit:
            panel["full"] = False
            panel["access_mode"] = "approve_writes" if cfg_access == "approve_writes" else "read_only"
        elif cfg_access == "approve_writes" and not panel.get("full"):
            panel["access_mode"] = "approve_writes"
        elif cfg_access == "read_only" and not panel.get("full") and panel.get("access_mode") == "full":
            panel["access_mode"] = "read_only"
        for a, st in (panel.get("agents") or {}).items():
            if not config.is_optional_agent(a):
                if def_web:
                    st["web"] = True
                    st["full_web"] = True
                elif explicit and not def_full:
                    st["full_web"] = False

    def _family(self, aid):
        return config.base_cli(aid) or self.agent_registry.reviewer_family(aid) or aid

    def set_current(self, chat):
        self._peek_chat_panel_extras(chat)
        chat.panel = self._normalize_panel(chat.panel)
        self._ensure_cli_sessions(chat)
        self.chat = chat
        self.cfg["current_chat"] = chat.id
        config.atomic_write_json(config.CONFIG_PATH, self.cfg)

    def save_cfg(self):
        config.atomic_write_json(config.CONFIG_PATH, self.cfg)

    # -- conversation turns and jobs (one at a time; `busy` guards them)
    def _set_job(self, text):
        with self.state_lock:
            self.job = text
        self.publish_event("activity", {"job": text})

    def _note(self, chat, text):
        with self.state_lock:
            chat.add("system", text, kind="system")
        self._bump_state("state", {"chat_id": chat.id})

    def _claim(self):
        """Take the busy flag. Call with state_lock held and after checking `busy`."""
        self.busy = True
        self.job = ""
        self.runner.cancel.clear()
        self.skipped_aids.clear()

    def _release_job(self):
        """Called under state_lock; never depend on disk I/O."""
        self.typing = []
        self.drafts = {}
        self.busy = False
        self.job = ""
        self.skipped_aids.clear()

    def _spawn(self, chat, fn, *args):
        """Always release the busy flag, even if saving an error note fails."""
        def run():
            try:
                fn(chat, *args)
            except Exception as e:
                try:
                    with self.state_lock:
                        chat.add("system", f"Something went wrong: {e}", kind="system")
                except Exception:
                    pass
            finally:
                with self.state_lock:
                    try:
                        if self.runner.cancel.is_set():
                            chat.add("system", "Stopped.", kind="system")
                    except Exception:
                        pass
                    finally:
                        self._release_job()
                self._bump_state("done", {"chat_id": chat.id, "busy": False})
                self._kick_next_queued(chat)
                self.update_memo_later(chat)

        try:
            threading.Thread(target=run, daemon=True).start()
        except Exception:
            with self.state_lock:
                self._release_job()
            self._bump_state("done", {"chat_id": chat.id, "busy": False})
            raise

    def _take_attachments(self, ids):
        """Pending uploads for a message, or None if one is missing / from another thread. Needs state_lock."""
        atts = []
        for uid in (ids or [])[:config.MAX_ATTACH_PER_MSG]:
            a = self.pending_uploads.get(str(uid))
            if not a or a.get("chat") != self.chat.id:
                return None
            atts.append(a)
        return atts

    def _add_user(self, text, atts, meta=None):
        old_seq, old_title = self.chat.seq, self.chat.title
        msg = self.chat.add("user", text.strip() or "(attachments)", meta=meta, save=False)
        try:
            if atts:
                msg["attachments"] = [{k: a[k] for k in ("id", "name", "kind", "mime", "size", "file")} for a in atts]
            self.chat.save()
        except Exception:
            self.chat.messages.pop()
            self.chat.seq, self.chat.title = old_seq, old_title
            raise
        for a in atts:
            self.pending_uploads.pop(a["id"], None)
        self._bump_state("state", {"chat_id": self.chat.id, "seq": msg["seq"]})
        return msg

    def _kick_next_queued(self, chat):
        next_q = None
        with self.state_lock:
            if self.busy or self.runner.cancel.is_set() or self.chat.id != chat.id:
                return
            for idx, q in enumerate(self.queued_messages):
                if q["chat_id"] == chat.id:
                    next_q = self.queued_messages.pop(idx)
                    break
            if next_q:
                for a in next_q["atts"]:
                    self.pending_uploads[a["id"]] = a
        if next_q:
            att_ids = [a["id"] for a in next_q["atts"]]
            self.start_turn(next_q["text"], "reply", att_ids, next_q["kids"], remote=False)

    def _drain_queued(self, chat):
        drained = 0
        with self.state_lock:
            remaining = []
            for q in self.queued_messages:
                if q["chat_id"] == chat.id:
                    try:
                        self._add_user(q["text"], q["atts"], meta={"kids_mode": q["kids"], "queued": True})
                        drained += 1
                    except OSError:
                        pass
                else:
                    remaining.append(q)
            self.queued_messages = remaining
        return drained

    def clear_queued(self, item_id=None):
        with self.state_lock:
            cid = self.chat.id
            if item_id:
                self.queued_messages = [q for q in self.queued_messages if not (q["chat_id"] == cid and q["id"] == item_id)]
            else:
                self.queued_messages = [q for q in self.queued_messages if q["chat_id"] != cid]
            rem = len([q for q in self.queued_messages if q["chat_id"] == cid])
        self._bump_state("state", {"chat_id": cid})
        return rem

    def send_or_queue(self, text, attachment_ids=None, kids="auto", remote=False, allow_queue=False, expect_chat=None):
        queued_cid = ""
        with self.state_lock:
            if expect_chat and self.chat.id != expect_chat:
                return False, _THREAD_CHANGED, False
            if self.busy and allow_queue and not remote:
                if self.chat.panel.get("conversation_mode") == "team" and attachment_ids:
                    return False, "Orchestrated preview supports local text-only requests.", False
                atts = self._take_attachments(attachment_ids)
                if atts is None:
                    return False, "An attachment is missing or belongs to another thread. Attach it again.", False
                if not text.strip() and not atts:
                    return False, "Empty message.", False
                self.queued_messages.append({
                    "id": uuid.uuid4().hex[:10],
                    "chat_id": self.chat.id,
                    "text": text,
                    "atts": atts,
                    "kids": kids if kids in ("auto", "on", "off") else "auto",
                    "ts": time.time(),
                })
                queued_cid = self.chat.id
        if queued_cid:
            self._bump_state("state", {"chat_id": queued_cid})
            return True, "", True
        ok, err = self.start_turn(text, "reply", attachment_ids, kids, remote=remote, expect_chat=expect_chat)
        return ok, err, False

    def start_turn(self, text, kind, attachment_ids=None, kids="auto", rounds=1, remote=False,
                   targets=None, meta=None, expect_chat=None):
        """Start a turn in the open thread. `targets` names who replies, instead of the @mentions in `text`;
        `meta` is stored with the user message; `expect_chat` refuses if another thread is open by now."""
        if self.chat.panel.get("conversation_mode") == "team" and targets is None:
            return self._start_team(text, kind, attachment_ids, remote)
        with self.state_lock:
            if expect_chat and self.chat.id != expect_chat:
                return False, _THREAD_CHANGED
            if self.chat.panel.get("conversation_mode") == "team":
                return False, "Conversation mode changed; retry."
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            panel = self.chat.panel
            if remote and (panel.get("full") or self._effective_access(panel) == "approve_writes" or any(a.get("mode") == "cli" and a.get("enabled") for a in panel["agents"].values())):
                return False, "LAN chat is restricted to normal read-only threads."
            if remote and (attachment_ids or kind != "reply"):
                return False, "LAN chat permits text replies only."
            enabled = [a for a in panel["order"] if panel["agents"][a]["enabled"]]
            if not enabled:
                return False, "Turn on at least one AI in this thread's lineup."
            mentioned = []
            broadcast = False
            if targets is not None:
                if not targets or any(a not in enabled for a in targets):
                    return False, "That AI is switched off in this thread."
                mentioned = list(targets)
            elif kind == "reply":
                explicit_native = []
                for m in config.MENTION_RE.finditer(text or ""):
                    t = config.MENTION_ALIASES[m.group(1).lower()]
                    if t == "all":
                        broadcast = True
                    elif t not in explicit_native:
                        explicit_native.append(t)
                explicit_opt = [
                    a.lower()
                    for a in _OPT_MENTION_RE.findall(text or "")
                ]
                if any(a not in enabled for a in explicit_opt):
                    return False, "The mentioned agent is unavailable or switched off."
                if any(a not in enabled for a in explicit_native):
                    return False, "The AI you mentioned is switched off in this thread."
                mentioned = list(enabled) if broadcast else (explicit_native + explicit_opt)
            leader = panel.get("leader")
            if mentioned:
                responders = [a for a in panel["order"] if a in mentioned and panel["agents"][a]["enabled"]]
                if not responders:
                    return False, "The AI you mentioned is switched off in this thread."
                if broadcast and leader and leader in responders:
                    responders = [leader] + [a for a in responders if a != leader]
            else:
                responders = list(enabled)
                if leader and leader in responders:
                    responders = [leader] + [a for a in responders if a != leader]
            use_leader_dispatch = (
                kind == "reply"
                and not mentioned
                and len(responders) > 1
                and bool(leader and leader in responders)
                and self._effective_dispatch_mode(self.chat) == "leader"
            )
            acp_turn = any(config.is_optional_agent(a) for a in responders)
            if acp_turn and (remote or panel.get("full") or attachment_ids):
                return False, "ACP chat preview requires local text-only, restricted-mode turns (no new attachments)."
            if kind == "discuss" and not any(m["role"] in self._agent_meta() and m["kind"] in config.HISTORY_KINDS
                                             for m in self.chat.messages):
                return False, "Nothing to discuss yet. Send a message first."
            atts = self._take_attachments(attachment_ids)
            if atts is None:
                return False, "An attachment is missing or belongs to another thread. Attach it again."
            if kind == "reply" and not text.strip() and not atts:
                return False, "Empty message."
            if kind == "reply":
                try:
                    self._add_user(text, atts, meta=dict(meta or {}, kids_mode=kids if kids in ("auto", "on", "off") else "auto"))
                except OSError:
                    return False, "Could not save the message. Check available storage and retry."
            self._claim()
            chat = self.chat
        self._bump_state("state", {"chat_id": chat.id, "busy": True})
        self._spawn(chat, self._turn, responders, kind, max(0, int(rounds or 0)) if kind == "discuss" else 1, use_leader_dispatch)
        return True, ""

    def _start_team(self, text, kind, attachment_ids, remote):
        with self.state_lock:
            if self.busy or self.chat.panel.get("conversation_mode") != "team":
                return False, "Conversation is busy or changed; retry."
            if kind != "reply" or remote or attachment_ids or not text.strip():
                return False, "Orchestrated preview supports local text-only requests."
            panel = self.chat.panel
            try:
                validate_team(panel["team"], [a for a,v in panel["agents"].items() if v["enabled"]], self._team_family)
            except ValueError as exc:
                return False, str(exc)
            try:
                self._add_user(text, [], meta={"kids_mode":"off"})
            except OSError:
                return False, "Could not save the message."
            self._claim()
            chat = self.chat
        self._bump_state("state", {"chat_id": chat.id, "busy": True})
        self._spawn(chat, self._team_turn, text)
        return True, ""

    def get_team_board(self) -> Optional[Dict[str, Any]]:
        """Return a deep copy of the active chat's persisted team DAG board, or None."""
        with self.state_lock:
            return copy.deepcopy(self.chat.team_board) if isinstance(self.chat.team_board, dict) else None

    def answer_team_question(self, task_id: Any, answer: Any) -> Dict[str, Any]:
        """Validate a pending AskUserQuestion answer and resume the paused team DAG board."""
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("Answer must be a non-empty string.")
        ans = answer.strip()
        if len(ans) > 8000:
            raise ValueError("Answer exceeds maximum length (8000 characters).")
        raw_tid = str(task_id or "").strip()

        with self.state_lock:
            if self.busy:
                raise RuntimeError("The AIs are still replying. Wait or press Stop.")
            board = self.chat.team_board
            if not isinstance(board, dict) or board.get("status") != "waiting_user":
                raise RuntimeError("No team task board is currently waiting for user input.")
            tasks = board.get("tasks")
            if not isinstance(tasks, list) or not tasks:
                raise RuntimeError("Active team task board has no tasks.")
            tid = raw_tid
            if not tid and isinstance(board.get("pending_question"), dict):
                tid = str(board["pending_question"].get("task_id") or "").strip()
            if not tid:
                raise ValueError("task_id is required.")
            target = next((t for t in tasks if isinstance(t, dict) and t.get("id") == tid), None)
            if target is None:
                raise ValueError(f"Unknown board task ID: {tid}")
            if target.get("status") != "waiting_user":
                raise RuntimeError(f"Task '{tid}' is not waiting for user input (status={target.get('status')}).")
            panel = self.chat.panel
            team = panel.get("team")
            if not isinstance(team, dict):
                raise RuntimeError("Active chat has no valid team configuration.")
            enabled = [a for a, v in panel["agents"].items() if v.get("enabled")]
            try:
                validate_team(team, enabled, self._team_family)
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc

            board_snap = copy.deepcopy(board)
            preview = copy.deepcopy(board_snap)
            preview["status"] = "running"
            preview["pending_question"] = None
            for t in preview["tasks"]:
                if t.get("id") == tid:
                    t["answer"] = ans
                    t["status"] = "pending"
                elif t.get("status") == "blocked":
                    t["status"] = "pending"

            self._add_user(ans, [], meta={"kids_mode": "off", "board_answer": {"task_id": tid}})
            self.chat.team_board = copy.deepcopy(preview)
            self.chat.save()
            self._claim()
            self.job = f"Resuming team · {tid}"
            chat = self.chat

        self._bump_state("board", {"chat_id": chat.id, "status": "running", "task_id": tid})
        try:
            self._spawn(chat, self._resume_team_turn, board_snap, tid, ans)
        except Exception:
            with self.state_lock:
                chat.team_board = board_snap
                try:
                    chat.save()
                except OSError:
                    pass
            raise
        return {"ok": True, "board": preview}

    def _run_team_exec(
        self,
        chat,
        *,
        task: Optional[str] = None,
        resume_board: Optional[Dict[str, Any]] = None,
        task_id: Optional[str] = None,
        answer: Optional[str] = None,
    ):
        from aigc.core.contracts import ProviderCallRequest
        panel = copy.deepcopy(chat.panel)
        team = panel["team"]
        access_mode = self._effective_access(panel)
        activity = []
        cfg_timeout = max(300, int(self.cfg.get("timeout_sec") or 300))
        deadline = time.monotonic() + max(1200, cfg_timeout * 4)
        history = [{"role": m["role"], "text":m["text"][:4000]} for m in chat.messages[:-1]
                   if m["kind"] in ("msg","summary")][-8:]
        cfg_roles = {str(k): str(v).strip() for k, v in (team.get("roles") or {}).items() if str(v).strip()}
        agent_roles = {a: str(m.get("role") or "").strip() for a, m in self._agent_meta().items() if str(m.get("role") or "").strip()}
        merged_roles = dict(cfg_roles)
        for k, v in agent_roles.items():
            merged_roles.setdefault(k, v)
        context = {"history":history,"goal":chat.goal,"steering":chat.steering,"agent_roles":merged_roles}
        effective_task = task if task is not None else str((resume_board or {}).get("task") or "")
        if effective_task:
            matched_skills = match_skills(effective_task, config.SKILLS_DIR)
            if matched_skills:
                skills_block = format_active_skills(matched_skills)
                if skills_block:
                    context["active_skills"] = skills_block

        last_saved_board = None

        def on_board_update(board_snap):
            nonlocal last_saved_board
            with self.state_lock:
                # board_snap is already a fresh detached copy from team.py emit().
                chat.team_board = board_snap
                if is_board_checkpoint(last_saved_board, board_snap):
                    try:
                        chat.save()
                        last_saved_board = board_snap
                    except OSError:
                        pass
            self._bump_state("board", {"chat_id": chat.id, "status": board_snap.get("status")})

        def call(aid, role, rules, prompt):
            if self.runner.cancel.is_set():
                raise InterruptedError("Team stopped.")
            meta_name = (self._agent_meta().get(aid) or {}).get("name") or aid
            self._set_job(role.capitalize()+" · "+meta_name)
            remaining = int(deadline - time.monotonic())
            if remaining <= 0:
                raise RuntimeError("Team time budget exhausted.")
            timeout = min(remaining, cfg_timeout)
            prompt_chars = len(rules or "") + len(prompt or "")
            if config.is_optional_agent(aid):
                backend = self.agent_registry.backend(aid, self.runner.cancel)
                approved_model = self.agent_registry.approved[aid]
                t_call = time.monotonic()
                try:
                    r = backend.invoke(ProviderCallRequest(aid=aid,role="worker",prompt=prompt,
                        system_prompt=rules,model=approved_model,timeout_sec=timeout,require_read_only=True))
                except Exception as exc:
                    self._record_usage(
                        aid, chat_id=chat.id, model=approved_model, stage=role, kind="team",
                        duration_ms=(time.monotonic() - t_call) * 1000.0,
                        prompt_chars=prompt_chars, response_chars=0, ok=False, error=str(exc),
                    )
                    raise
                self._record_usage(
                    aid, chat_id=chat.id, model=r.model_version or approved_model, stage=role, kind="team",
                    duration_ms=(time.monotonic() - t_call) * 1000.0,
                    prompt_chars=prompt_chars, response_chars=len(r.text or ""),
                    ok=bool(r.ok), error="" if r.ok else str(r.error or ""),
                )
                if not r.ok:
                    raise RuntimeError("Selected ACP agent failed; no fallback.")
                return r.text
            base = config.base_cli(aid)
            if not base:
                raise RuntimeError(f"Unsupported team agent: {aid}")
            binp = resolve_bin(base, self.cfg)
            if not binp:
                raise RuntimeError("Selected native agent is unavailable; no fallback.")
            is_exec = (role == "executor")
            is_json_stage = role in ("orchestrator", "coordinator")
            ag_cfg = panel["agents"][aid]
            use_approve_writes = (access_mode == "approve_writes") and is_exec and bool(panel.get("workdir"))
            use_full = bool(panel.get("full")) and is_exec
            use_mode = ag_cfg.get("mode", "normal") if is_exec else "normal"
            use_web = bool(ag_cfg.get("full_web") if (use_full or use_approve_writes) else ag_cfg.get("web")) if is_exec else False
            sel = dict(ag_cfg, aid=aid, mode=use_mode, full=use_full, web=use_web)
            if is_json_stage:
                sel["effort"] = "low"
            cwd = config.WORK_DIR
            wt_info = None
            wt_session_id = ""
            wt_repo_dir = ""
            if use_approve_writes:
                cand = Path(os.path.expanduser(panel["workdir"]))
                if not cand.is_dir():
                    raise RuntimeError(f"Folder for Approve-Writes mode not found: {cand}")
                wt_repo_dir = str(cand.resolve())
                wt_session_id = f"aw-{uuid.uuid4().hex[:12]}"
                wt_info = self.worktrees.create_worktree(wt_repo_dir, wt_session_id)
                cwd = Path(wt_info["worktree_dir"])
                sel["full"] = True
                sel["mode"] = "cli"
                sel["access_mode"] = "approve_writes"
                sel["worktree_dir"] = str(cwd)
                sel["repo_dir"] = wt_repo_dir
            elif is_exec and (use_mode == "cli" or use_full):
                if panel.get("workdir"):
                    cand = Path(os.path.expanduser(panel["workdir"]))
                    if cand.is_dir():
                        cwd = cand
                elif use_full:
                    cwd = Path.home()
            draft = Draft(self, aid) if is_exec else QuietDraft()
            if is_exec:
                with self.state_lock:
                    if aid not in self.typing:
                        self.typing.append(aid)
                    self.drafts[aid] = {"text": "", "status": "working", "thinking": "", "steps": [], "since": time.time()}
            t_call = time.monotonic()
            keep_wt = False
            try:
                r = catalog.RUNNERS[base](self.runner, binp, sel, cwd, rules, prompt, timeout, draft, {"images": [], "dirs": []})
            except Exception as exc:
                self._record_usage(
                    aid, chat_id=chat.id, model=sel.get("model") or "", stage=role, kind="team",
                    duration_ms=(time.monotonic() - t_call) * 1000.0,
                    prompt_chars=prompt_chars, response_chars=0, ok=False, error=str(exc),
                )
                if wt_info is not None:
                    try:
                        self.worktrees.discard_worktree(wt_repo_dir, wt_info["worktree_dir"], session_id=wt_session_id)
                    except Exception:
                        pass
                raise
            finally:
                if is_exec:
                    with self.state_lock:
                        if aid in self.typing:
                            self.typing.remove(aid)
                        self.drafts.pop(aid, None)
            used_model = (r.get("meta") or {}).get("model") or sel.get("model") or ""
            call_ok = bool(r.get("ok")) and not self.runner.cancel.is_set()
            call_err = "" if call_ok else ("cancelled" if self.runner.cancel.is_set() else str(r.get("error") or ""))
            self._record_usage(
                aid, chat_id=chat.id, model=used_model, stage=role, kind="team",
                duration_ms=(time.monotonic() - t_call) * 1000.0,
                prompt_chars=prompt_chars, response_chars=len(r.get("text") or ""),
                ok=call_ok, error=call_err,
            )
            if wt_info is not None:
                try:
                    if call_ok:
                        patch_data = self.worktrees.collect_patch(
                            wt_info["worktree_dir"], base_commit=wt_info.get("base_commit", "")
                        )
                        if int(patch_data.get("files_changed") or 0) > 0:
                            from aigc.verification.diff_review import build_patch_artifact
                            artifact = build_patch_artifact(
                                patch_data,
                                session_id=wt_session_id,
                                repo_dir=wt_repo_dir,
                                worktree_dir=wt_info["worktree_dir"],
                                base_commit=wt_info.get("base_commit", ""),
                                agent=aid,
                            )
                            pa_dict = artifact.to_dict()
                            with self.state_lock:
                                chat.patches.append(pa_dict)
                                chat.rev += 1
                                chat.save()
                            keep_wt = True
                            self._bump_state("patch", {"chat_id": chat.id, "patch_id": pa_dict["id"], "status": pa_dict["status"]})
                finally:
                    if not keep_wt:
                        try:
                            self.worktrees.discard_worktree(wt_repo_dir, wt_info["worktree_dir"], session_id=wt_session_id)
                        except Exception:
                            pass
            if not r.get("ok"):
                was_skipped = (r.get("aborted") == "skipped" or aid in self.skipped_aids) and not self.runner.cancel.is_set()
                self.skipped_aids.discard(aid)
                if was_skipped and is_exec:
                    return "(Skipped by user)"
                if r.get("timed_out"):
                    raise RuntimeError(f"Selected native agent failed ({meta_name}): timed out after {timeout}s")
                detail = str(r.get("error") or "").strip()[:300]
                raise RuntimeError(f"Selected native agent failed ({meta_name}): {detail}" if detail else f"Selected native agent failed ({meta_name}); no fallback.")
            return r.get("text","")

        def record(role,aid,status,text):
            activity.append({"role":role,"agent":aid,"status":status,"text":text[:12000]})
            self.publish_event("activity", {"chat_id": chat.id, "role": role, "agent": aid, "status": status})

        author=team["orchestrator"]
        allow_exec_tools = (
            bool(panel.get("full"))
            or (access_mode == "approve_writes" and bool(panel.get("workdir")))
            or any((panel["agents"].get(a) or {}).get("mode") == "cli" for a in (team.get("executors") or []))
        )
        try:
            if resume_board is not None:
                res = resume_team_board(
                    resume_board,
                    task_id,
                    answer,
                    team,
                    context,
                    call,
                    self.runner.cancel.is_set,
                    record,
                    allow_tools=allow_exec_tools,
                    seed=chat.id,
                    on_board_update=on_board_update,
                )
            else:
                res = run_team(
                    team,
                    task,
                    context,
                    call,
                    self.runner.cancel.is_set,
                    record,
                    allow_tools=allow_exec_tools,
                    seed=chat.id,
                    on_board_update=on_board_update,
                )
            with self.state_lock:
                if isinstance(getattr(res, "board", None), dict):
                    chat.team_board = copy.deepcopy(res.board)
                if getattr(res, "paused", False):
                    pq = copy.deepcopy(getattr(res, "pending_question", None) or (res.board or {}).get("pending_question") or {})
                    q_tid = str(pq.get("task_id") or "").strip()
                    q_agent = str(pq.get("agent") or author).strip()
                    q_name = (self._agent_meta().get(q_agent) or {}).get("name") or q_agent
                    q_text = str(pq.get("question") or "").strip()
                    notice = (
                        f"Question from {q_name} (task `{q_tid}`): {q_text}"
                        if q_tid
                        else f"Question from {q_name}: {q_text}"
                    )
                    msg_role = q_agent if q_agent in panel["agents"] else author
                    chat.add(
                        msg_role,
                        notice,
                        kind="msg",
                        meta={
                            "team_run": True,
                            "team_paused": True,
                            "pending_question": pq,
                            "team_activity": activity,
                            "team_calls": res.calls,
                            "team_verified": False,
                        },
                    )
                elif not self.runner.cancel.is_set():
                    chat.add(
                        author,
                        res.answer,
                        meta={
                            "team_run": True,
                            "team_activity": activity,
                            "team_calls": res.calls,
                            "team_verified": res.verified,
                        },
                    )
            self._bump_state("board", {"chat_id": chat.id, "status": (chat.team_board or {}).get("status")})
            self._bump_state("state", {"chat_id": chat.id})
        except Exception as exc:
            with self.state_lock:
                stopped = self.runner.cancel.is_set()
                chat.add(author,"Team stopped." if stopped else str(exc)[:2000],kind="error",
                         meta={"team_run":True,"team_activity":activity,"team_calls":len(activity),
                               "team_verified":False,"stopped":stopped})
            self._bump_state("board", {"chat_id": chat.id, "status": (chat.team_board or {}).get("status")})
            self._bump_state("state", {"chat_id": chat.id})

    def _team_turn(self, chat, task):
        self._run_team_exec(chat, task=task)

    def _resume_team_turn(self, chat, board, task_id, answer):
        self._run_team_exec(chat, resume_board=board, task_id=task_id, answer=answer)

    def _run_agent(self, chat, aid, history, kind, over=None, allow_resume=True):
        """Run one AI on `history`, streaming into its draft. `over` overrides its thread settings
        (model, effort, mode, web, full, access_mode). Returns (result, meta, partial text)."""
        with self.state_lock:
            if aid not in self.typing:
                self.typing.append(aid)
            self.drafts[aid] = {"text": "", "status": "starting", "since": time.time()}
            panel = copy.deepcopy(chat.panel)
            memo = dict(chat.memo or {})
            goal, steering = chat.goal, chat.steering
            use_cli_resume = bool(allow_resume and kind in ("reply", "discuss") and self._effective_cli_resume(chat))
            sessions = self._ensure_cli_sessions(chat)
            prev_session = str(sessions.get(aid) or "").strip() if use_cli_resume else ""
        over = dict(over or {})
        over_access = over.pop("access_mode", None)
        explicit_full_override = "full" in over
        if explicit_full_override:
            panel["full"] = bool(over.pop("full"))
            if panel["full"]:
                panel["access_mode"] = "full"
            elif panel.get("access_mode") == "full":
                panel["access_mode"] = "read_only"
        if over_access in _ACCESS_MODES:
            panel["access_mode"] = over_access
            panel["full"] = (over_access == "full")
        access_mode = self._effective_access(panel)
        if kind == "summary" or (explicit_full_override and not panel.get("full") and over_access != "approve_writes"):
            if access_mode == "approve_writes":
                access_mode = "read_only"
        panel["agents"][aid].update({k: v for k, v in over.items() if k in panel["agents"][aid]})
        cfg = self.cfg
        if config.is_optional_agent(aid):
            return self._run_acp(chat, aid, history, kind, panel, memo, goal, steering)
        base = config.base_cli(aid)
        binp = resolve_bin(base, cfg)
        t0 = time.time()
        sel = dict(
            panel["agents"][aid],
            aid=aid,
            full=bool(panel.get("full")),
            cli_resume=use_cli_resume,
            cli_session=prev_session,
        )
        if sel["full"]:
            sel["web"] = bool(sel.get("full_web", False))
        cwd = config.WORK_DIR
        folder_err = ""
        use_approve_writes = (access_mode == "approve_writes") and bool(panel.get("workdir"))
        wt_info = None
        wt_session_id = ""
        wt_repo_dir = ""
        if use_approve_writes:
            repo_cand = Path(os.path.expanduser(panel["workdir"]))
            if not repo_cand.is_dir():
                folder_err = f"Folder for Approve-Writes mode not found: {repo_cand}"
            else:
                wt_repo_dir = str(repo_cand.resolve())
        elif (sel["mode"] == "cli" or sel["full"]) and panel.get("workdir"):
            cwd = Path(os.path.expanduser(panel["workdir"]))
            if not cwd.is_dir():
                folder_err = f"Folder for CLI mode not found: {cwd}"
        if not binp:
            res = {
                "ok": False,
                "error": f"`{config.AGENT_META[base]['cli']}` not found on PATH. Install it or set its path in Settings.",
                "meta": {},
            }
        elif folder_err:
            res = {"ok": False, "error": folder_err, "meta": {}}
        else:
            kids_mode = next(((m.get("meta") or {}).get("kids_mode", "auto") for m in reversed(history)
                              if m.get("role") == "user" and m.get("kind") == "msg"), "off")
            if kids_mode not in ("auto", "on", "off"):
                kids_mode = "off"
            latest_user_text = next(
                ((m.get("text") or "") for m in reversed(history)
                 if m.get("role") == "user" and m.get("kind") == "msg"),
                "",
            )
            skills_block = ""
            if kind != "summary" and latest_user_text:
                matched_skills = match_skills(latest_user_text, config.SKILLS_DIR)
                if matched_skills:
                    skills_block = format_active_skills(matched_skills)

            prompt_panel = panel
            if use_approve_writes:
                wt_session_id = f"aw-{uuid.uuid4().hex[:12]}"
                try:
                    wt_info = self.worktrees.create_worktree(wt_repo_dir, wt_session_id)
                except Exception as exc:
                    wt_info = None
                    res = {"ok": False, "error": f"Could not create isolated worktree: {exc}", "meta": {}}
                else:
                    cwd = Path(wt_info["worktree_dir"])
                    sel["full"] = True
                    sel["mode"] = "cli"
                    sel["web"] = bool(sel.get("full_web", False))
                    sel["access_mode"] = "approve_writes"
                    sel["worktree_dir"] = str(cwd)
                    sel["repo_dir"] = wt_repo_dir
                    prompt_panel = copy.deepcopy(panel)
                    prompt_panel["full"] = True
                    prompt_panel["workdir"] = str(cwd)

            if not use_approve_writes or wt_info is not None:
                keep_wt = False
                try:
                    rules, convo, att = build_prompt(
                        aid, cfg, prompt_panel, history, kind, cwd, chat.id, memo, goal, steering,
                        kids_mode=kids_mode, agent_meta=self._agent_meta(), skills_block=skills_block,
                    )
                    before = snapshot_dir(cwd) if (access_mode == "full" and sel["full"]) else None
                    if self.runner.cancel.is_set():
                        res = {"ok": False, "error": "cancelled", "aborted": "cancelled", "meta": {}}
                    else:
                        timeout_sec = int(cfg.get("timeout_sec") or 300)
                        if aid == final_output.AR_AUDITOR and kind in ("reply", "discuss"):
                            sel["audit_watchdog"] = True
                            timeout_sec = 1200
                        t_call = time.monotonic()
                        res = catalog.RUNNERS[base](
                            self.runner, binp, sel, cwd, rules, convo, timeout_sec,
                            Draft(self, aid), att,
                        )
                        if (
                            use_cli_resume
                            and prev_session
                            and not res.get("ok")
                            and not res.get("aborted")
                            and not self.runner.cancel.is_set()
                            and _is_stale_session_error(res.get("error") or "")
                        ):
                            used_model = (res.get("meta") or {}).get("model") or sel.get("model") or ""
                            self._record_usage(
                                aid, chat_id=chat.id, model=used_model, stage=kind, kind=kind,
                                duration_ms=(time.monotonic() - t_call) * 1000.0,
                                prompt_chars=len(rules or "") + len(convo or ""),
                                response_chars=len(res.get("text") or ""),
                                ok=False,
                                error=str(res.get("error") or ""),
                            )
                            with self.state_lock:
                                self._ensure_cli_sessions(chat).pop(aid, None)
                                self.drafts[aid] = {"text": "", "status": "retrying fresh session", "since": time.time()}
                            fresh_sel = dict(sel, cli_session="")
                            t_call = time.monotonic()
                            res = catalog.RUNNERS[base](
                                self.runner, binp, fresh_sel, cwd, rules, convo, timeout_sec,
                                Draft(self, aid), att,
                            )
                        if self.runner.cancel.is_set():
                            res = dict(res, ok=False, error="cancelled", aborted="cancelled")
                        if use_cli_resume and res.get("ok"):
                            returned_sid = _extract_session_id((res.get("meta") or {}).get("cli_session"))
                            if returned_sid:
                                with self.state_lock:
                                    self._ensure_cli_sessions(chat)[aid] = returned_sid
                        used_model = (res.get("meta") or {}).get("model") or sel.get("model") or ""
                        self._record_usage(
                            aid, chat_id=chat.id, model=used_model, stage=kind, kind=kind,
                            duration_ms=(time.monotonic() - t_call) * 1000.0,
                            prompt_chars=len(rules or "") + len(convo or ""),
                            response_chars=len(res.get("text") or ""),
                            ok=bool(res.get("ok")),
                            error="" if res.get("ok") else str(res.get("error") or ""),
                        )
                    if wt_info is not None:
                        if res.get("ok") and not is_pass(res.get("text") or "") and not self.runner.cancel.is_set():
                            patch_data = self.worktrees.collect_patch(
                                wt_info["worktree_dir"], base_commit=wt_info.get("base_commit", "")
                            )
                            if int(patch_data.get("files_changed") or 0) > 0:
                                from aigc.verification.diff_review import build_patch_artifact
                                artifact = build_patch_artifact(
                                    patch_data,
                                    session_id=wt_session_id,
                                    repo_dir=wt_repo_dir,
                                    worktree_dir=wt_info["worktree_dir"],
                                    base_commit=wt_info.get("base_commit", ""),
                                    agent=aid,
                                )
                                res = dict(res, patch_artifact=artifact.to_dict())
                                keep_wt = True
                    if before is not None:
                        try:
                            res = dict(res, changed=(diff_snapshots(before, snapshot_dir(cwd)), str(cwd)))
                        except Exception:       # the note is a convenience; never fail the turn over it
                            pass
                finally:
                    if wt_info is not None and not keep_wt:
                        try:
                            self.worktrees.discard_worktree(wt_repo_dir, wt_info["worktree_dir"], session_id=wt_session_id)
                        except Exception:
                            pass
        secs = round(time.time() - t0, 1)
        with self.state_lock:
            if aid in self.typing:
                self.typing.remove(aid)
            dpop = self.drafts.pop(aid, None) or {}
            partial = dpop.get("text", "").strip()
            d_think = (dpop.get("thinking") or "").strip()[:16000]
            d_steps = list(dpop.get("steps") or [])[-40:]
        meta = dict(res.get("meta") or {}, secs=secs, mode=sel["mode"], agent_name=self._agent_meta().get(aid, {}).get("name", aid))
        if isinstance(res.get("patch_artifact"), dict) and res["patch_artifact"].get("id"):
            meta["patch_id"] = res["patch_artifact"]["id"]
        if d_think:
            meta["thinking"] = d_think
        if d_steps:
            meta["steps"] = d_steps
        if not res.get("ok") and sel.get("audit_watchdog"):
            error = res.get("timeout_reason") or res.get("error") or "Audit failed."
            partial = partial or str(res.get("partial") or "").strip()
            if partial:
                error += "\nIncomplete auditor output (unverified):\n" + partial
            res = dict(res, error=error)
        elif not res.get("ok") and res.get("timed_out"):
            res = dict(res, error=f"Timed out after {cfg.get('timeout_sec')} s.\n{res.get('error') or ''}".strip())
        return res, meta, partial

    def _run_acp(self, chat, aid, history, kind, panel, memo, goal, steering):
        from aigc.core.budget import Blocked, Cancelled
        from aigc.core.contracts import ProviderCallRequest

        t0 = time.monotonic()
        t_call = t0
        invoked = False
        prompt_chars = 0
        approved_model = ""
        draft = Draft(self, aid)
        meta = {"backend": "acp", "mode": "normal", "agent_name": self._agent_meta().get(aid, {}).get("name", aid)}
        res = {"ok": False, "error": "ACP agent is not enabled."}
        try:
            if aid not in self.agent_registry.chat_ids() or panel.get("full"):
                raise Blocked("ACP chat is not approved or Full access is enabled.")
            kids_mode = next(((m.get("meta") or {}).get("kids_mode", "auto") for m in reversed(history)
                              if m.get("role") == "user" and m.get("kind") == "msg"), "off")
            if kids_mode not in ("auto", "on", "off"):
                kids_mode = "off"
            latest_user_text = next(
                ((m.get("text") or "") for m in reversed(history)
                 if m.get("role") == "user" and m.get("kind") == "msg"),
                "",
            )
            skills_block = ""
            if kind != "summary" and latest_user_text:
                matched_skills = match_skills(latest_user_text, config.SKILLS_DIR)
                if matched_skills:
                    skills_block = format_active_skills(matched_skills)
            # ACP preview sends only text; do not send paths or extracted content of historical attachments.
            clean_history = [{k: v for k, v in m.items() if k != "attachments"} for m in history]
            rules, convo, _att = build_prompt(aid, self.cfg, panel, clean_history, kind, config.WORK_DIR,
                                               chat.id, memo, goal, steering, kids_mode=kids_mode,
                                               agent_meta=self._agent_meta(), skills_block=skills_block)
            prompt_chars = len(rules or "") + len(convo or "")
            approved_model = self.agent_registry.approved[aid]
            # A fresh scratch workspace is allocated by ACP, never the user's selected project.
            draft.status("negotiating ACP")
            backend = self.agent_registry.backend(aid, self.runner.cancel, on_chunk=draft.append)
            t_call = time.monotonic()
            invoked = True
            result = backend.invoke(ProviderCallRequest(aid=aid, role="worker", prompt=convo,
                                    system_prompt=rules, model=approved_model,
                                    timeout_sec=int(self.cfg.get("timeout_sec") or 300), require_read_only=True))
            res = {"ok": result.ok, "text": result.text, "error": result.error,
                   "timed_out": result.timed_out, "aborted": result.aborted}
            meta.update(result.meta, model=result.model_version, mode="normal")
        except Cancelled:
            res = {"ok": False, "error": "cancelled", "aborted": "cancelled"}
        except Blocked as exc:
            res = {"ok": False, "error": str(exc)}
        finally:
            with self.state_lock:
                if aid in self.typing:
                    self.typing.remove(aid)
                partial = (self.drafts.pop(aid, None) or {}).get("text", "").strip()
        if self.runner.cancel.is_set():
            res.update(ok=False, error="cancelled", aborted="cancelled")
        if invoked:
            self._record_usage(
                aid, chat_id=chat.id, model=meta.get("model") or approved_model, stage=kind, kind=kind,
                duration_ms=(time.monotonic() - t_call) * 1000.0,
                prompt_chars=prompt_chars,
                response_chars=len(res.get("text") or ""),
                ok=bool(res.get("ok")),
                error="" if res.get("ok") else str(res.get("error") or ""),
            )
        meta["secs"] = round(time.monotonic() - t0, 1)
        return res, meta, partial

    def _files_note(self, chat, aid, res, outcome):
        """After a Full access turn: list what changed in the working folder. Needs state_lock."""
        if not res.get("changed"):
            return
        diff, root = res["changed"]
        text = files_note(diff, root, self._agent_meta().get(aid, {}).get("name", aid), outcome)
        if text:
            chat.add("system", text, kind="files", meta={"after": aid})

    def _save_final_output(self, chat, final_msg):
        """Thread `save_final` (set by a preset): write the final seat's section to a file exactly as written,
        then note the word-level diff against the draft seat's section for the same page. Never fails the turn."""
        try:
            sf = final_output.clean_save_final((chat.panel or {}).get("save_final"))
            if not sf or final_msg.get("role") != sf["seat"] or final_msg.get("kind") != "msg":
                return
            with self.state_lock:
                before = [m for m in chat.messages if (m.get("seq") or 0) < (final_msg.get("seq") or 0)]
                meta = self._agent_meta()
            if sf["seat"] == final_output.AR_JUDGE and not final_output.audit_ready(before):
                self._note(chat, "Audit incomplete. No final transcription saved.")
                return
            name = (meta.get(sf["seat"]) or {}).get("name") or sf["seat"]
            lines = final_output.extract_section(final_msg.get("text"), sf["section"])
            if not lines:
                self._note(chat, f"Not saved: {name}'s reply has no === {sf['section']} === section.")
                return
            lines = final_output.strip_line_labels(lines)
            page = next((m for m in reversed(before)
                         if m.get("role") == "user" and m.get("kind") == "msg" and m.get("attachments")), None)
            atts = (page or {}).get("attachments") or []
            att_name = next((a.get("name") for a in atts if a.get("kind") == "image"), "") or (
                atts[0].get("name") if atts else "")
            stem = final_output.safe_stem(att_name or chat.title)
            path, written = final_output.save_lines(Path(os.path.expanduser(sf["dir"])), stem, lines)
            home = str(Path.home())
            shown = "~" + str(path)[len(home):] if str(path).startswith(home + os.sep) else str(path)
            unsure = sum(line.count("[?]") for line in lines)
            text = (f"{'Saved' if written else 'Already saved'} {name}'s final text to {shown} "
                    f"({len(lines)} lines, {unsure} [?]).")
            if sf.get("draft_seat"):
                dname = (meta.get(sf["draft_seat"]) or {}).get("name") or sf["draft_seat"]
                floor = (page or {}).get("seq") or 0
                draft_msg = next((m for m in reversed(before) if (m.get("seq") or 0) > floor
                                  and m.get("role") == sf["draft_seat"] and m.get("kind") == "msg"), None)
                draft = final_output.extract_section((draft_msg or {}).get("text"), sf["draft_section"])
                label = sf["draft_section"].lower()
                if not draft:
                    text += f" Not compared: no {label} from {dname} for this page."
                else:
                    changes = final_output.line_changes(final_output.strip_line_labels(draft), lines)
                    if not changes:
                        text += f" Identical to {dname}'s {label}: no changes."
                    else:
                        head = changes[:final_output.MAX_CHANGES_SHOWN]
                        more = len(changes) - len(head)
                        text += (f" {len(changes)} change(s) from {dname}'s {label}: " + " | ".join(head)
                                 + (f" | and {more} more" if more else ""))
            self._note(chat, text)
        except Exception as exc:   # saving must never break the turn
            try:
                self._note(chat, f"Final text not saved: {exc}")
            except Exception:
                pass

    def _one(self, chat, aid, history, kind, *, audit_retry=False):
        """One AI's turn in a round. Returns 'ok', 'pass', 'error' or 'stopped'."""
        if audit_retry:
            res, meta, partial = self._run_agent(chat, aid, history, kind, allow_resume=False)
        else:
            res, meta, partial = self._run_agent(chat, aid, history, kind)
        meta["turn"] = kind
        added_msg = None
        patch_artifact = res.get("patch_artifact") if isinstance(res.get("patch_artifact"), dict) else None
        patch_attached = None
        with self.state_lock:
            was_skipped = (res.get("aborted") == "skipped" or aid in self.skipped_aids) and not self.runner.cancel.is_set()
            self.skipped_aids.discard(aid)
            if was_skipped and not res.get("ok"):
                chat.add(aid, "", kind="pass", meta=dict(meta, skipped=True))
                outcome = "skipped"
            elif self.runner.cancel.is_set() and not res.get("ok"):
                if partial:      # Stop pressed mid-reply: keep what had streamed so far
                    chat.add(aid, partial, meta=dict(meta, stopped=True))
                outcome = "stopped"
            elif res.get("ok"):
                if is_pass(res["text"]):
                    chat.add(aid, "", kind="pass", meta=meta)
                    outcome = "pass"
                else:
                    if patch_artifact and patch_artifact.get("id"):
                        meta["patch_id"] = patch_artifact["id"]
                        added_msg = chat.add(aid, res["text"], meta=meta, save=False)
                        added_msg["patch_id"] = patch_artifact["id"]
                        chat.patches.append(patch_artifact)
                        chat.save()
                        patch_attached = patch_artifact
                    else:
                        added_msg = chat.add(aid, res["text"], meta=meta)
                    outcome = "ok"
            else:
                chat.add(aid, res.get("error") or "Unknown error", kind="error", meta=meta)
                outcome = "error"
            self._files_note(chat, aid, res, outcome)
        if patch_attached is not None:
            self._bump_state("patch", {"chat_id": chat.id, "patch_id": patch_attached["id"], "status": patch_attached.get("status", "pending_approval")})
        self._bump_state("state", {"chat_id": chat.id})
        if (
            outcome == "ok"
            and added_msg is not None
            and kind == "reply"
            and aid in config.AGENT_IDS
            and not self.runner.cancel.is_set()
            and config.is_orchestration_enabled(self.cfg)
            and self._should_auto_verify(added_msg, history)
            and not (chat.panel or {}).get("full")
        ):
            self._auto_verify_message(chat, added_msg, history)
        if (aid == final_output.AR_AUDITOR and kind in ("reply", "discuss")
                and outcome == "error" and res.get("timed_out") and not res.get("aborted")
                and not audit_retry and not self.runner.cancel.is_set()):
            self._note(chat, "Arabic Auditor timed out. Retrying once in a fresh session.")
            return self._one(chat, aid, history, kind, audit_retry=True)
        return outcome

    def _round_once(self, chat, responders, kind):
        # A thread whose preset fixes the speaking order (planners before executors) always runs in turn,
        # so later seats see the earlier replies even when the global mode is parallel.
        round_start = len(chat.messages)
        ordered = (chat.panel or {}).get("speak_order") == "participants" or final_output.AR_JUDGE in responders
        if self.cfg.get("mode") == "parallel" and not ordered and not any(config.is_optional_agent(a) for a in responders):
            snapshot = list(chat.messages)
            out = {}

            def work(a):
                out[a] = self._one(chat, a, snapshot, kind)

            threads = [threading.Thread(target=work, args=(a,), daemon=True) for a in responders]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            return [out.get(a) for a in responders]
        outs = []
        for idx, a in enumerate(responders):
            if self.runner.cancel.is_set():
                break
            if a == final_output.AR_JUDGE and not final_output.audit_ready(chat.messages[round_start:]):
                self._note(chat, "Audit incomplete. Judge skipped and no final transcription saved. "
                                 "Check the Scribe and Auditor replies, then rerun the page.")
                outs.append("error")
                continue
            outs.append(self._one(chat, a, list(chat.messages), kind))
            if idx < len(responders) - 1 and not self.runner.cancel.is_set():
                self._drain_queued(chat)
        return outs

    def _leader_directed_round(self, chat, responders, kind):
        """Run the leader first; run only explicitly delegated peer(s) in mention order, or stop solo."""
        leader = responders[0]
        peers = responders[1:]
        if self.runner.cancel.is_set():
            return []
        with self.state_lock:
            before_seq = chat.seq
        leader_outcome = self._one(chat, leader, list(chat.messages), kind)
        if self.runner.cancel.is_set() or leader_outcome != "ok":
            return [leader_outcome]
        with self.state_lock:
            leader_msg = next(
                (m for m in reversed(chat.messages) if m["seq"] > before_seq and m["role"] == leader and m["kind"] == "msg"),
                None,
            )
            leader_text = (leader_msg or {}).get("text") or ""
            agent_meta = self._agent_meta()
        delegated = _parse_leader_delegations(leader_text, peers, agent_meta)
        if not delegated:
            if peers and leader_msg is not None and not self.runner.cancel.is_set():
                # Make the solo stop visible: otherwise the group looks stuck until Keep discussing.
                lname = (agent_meta.get(leader) or {}).get("name") or leader
                self._note(chat, f"Only {lname} (leader) replied: it @mentioned no one, so the others stayed quiet. "
                                 "Keep discussing brings them in; Dispatch: All makes everyone reply.")
            return [leader_outcome]
        if not self.runner.cancel.is_set():
            self._drain_queued(chat)
        return [leader_outcome] + self._round_once(chat, delegated, kind)

    def _auto_rounds(self, chat, responders, turn_start):
        """Thread `repeat_until` (set by a preset): after a reply round, run up to N more rounds while the deciding
        seat's latest reply ends with `NEXT: ANOTHER ROUND`. Each decision, a missing NEXT: line and the cap are noted."""
        rep = final_output.clean_repeat_until((chat.panel or {}).get("repeat_until"))
        if not rep or rep["seat"] not in responders:
            return
        name = (self._agent_meta().get(rep["seat"]) or {}).get("name") or rep["seat"]
        total = 1 + rep["max_extra_rounds"]
        since = turn_start
        for done in range(1, total + 1):
            if self.runner.cancel.is_set():
                return
            with self.state_lock:
                msg = next((m for m in reversed(chat.messages) if (m.get("seq") or 0) > since
                            and m.get("role") == rep["seat"] and m.get("kind") == "msg"), None)
                since = chat.seq
            if msg is None:
                self._note(chat, f"Stopped after round {done}: no reply from {name} to decide on another round.")
                return
            verdict = final_output.parse_next(msg.get("text"))
            if verdict == "DONE":
                return
            if not verdict:
                self._note(chat, f"Stopped after round {done}: {name} gave no NEXT: line.")
                return
            if done == total:
                self._note(chat, f"Stopped after {total} rounds, the cap: {name} still asked for another round. "
                                 "Anything unsettled stays marked [?].")
                return
            self._note(chat, f"{name} asked for another round: round {done + 1} of up to {total}.")
            self._set_job(f"Round {done + 1} of up to {total}")
            self._round_once(chat, responders, "discuss")

    def _save_turn_final(self, chat, turn_start):
        """Thread `save_final`: once a turn is over, save the final seat's latest reply from this turn."""
        sf = final_output.clean_save_final((chat.panel or {}).get("save_final"))
        if not sf:
            return
        with self.state_lock:
            msg = next((m for m in reversed(chat.messages) if (m.get("seq") or 0) > turn_start
                        and m.get("role") == sf["seat"] and m.get("kind") == "msg"), None)
            if sf["seat"] == final_output.AR_JUDGE:
                if self.runner.cancel.is_set() or not msg or any(
                    m.get("role") in (final_output.AR_SCRIBE, final_output.AR_AUDITOR, final_output.AR_JUDGE, "user")
                    and m["seq"] > msg["seq"] for m in chat.messages
                ):
                    return  # never export a previous round after an incomplete one
        if msg is not None:
            self._save_final_output(chat, msg)

    def _turn(self, chat, responders, kind, rounds, leader_dispatch=False):
        """A reply round, or `rounds` rounds of discussion (0 = until Stop or until nobody has anything new)."""
        with self.state_lock:
            turn_start = chat.seq
        if kind != "discuss":
            if leader_dispatch and len(responders) > 1:
                self._leader_directed_round(chat, responders, kind)
            else:
                self._round_once(chat, responders, kind)
                self._auto_rounds(chat, responders, turn_start)
            self._save_turn_final(chat, turn_start)
            return
        n = 0
        while not self.runner.cancel.is_set() and (rounds == 0 or n < rounds):
            n += 1
            self._set_job(f"Round {n} of {rounds}" if rounds else f"Round {n} · until you press Stop")
            outs = self._round_once(chat, responders, "discuss")
            if self.runner.cancel.is_set():
                break
            has_next = (rounds == 0 or n < rounds)
            if not any(o == "ok" for o in outs):
                if has_next and self._drain_queued(chat) > 0:
                    continue
                if outs and all(o == "pass" for o in outs):
                    why = "everyone passed"
                elif outs and all(o == "error" for o in outs):
                    why = "every AI hit an error"
                else:
                    why = "nobody had anything new"
                self._note(chat, f"Discussion ended after round {n}: {why}.")
                break
            if has_next:
                self._drain_queued(chat)
        self._save_turn_final(chat, turn_start)

    # Sum up
    def start_summary(self, aid):
        if aid not in config.AGENT_IDS:
            return False, "Pick GPT, Gemini or Claude."
        with self.state_lock:
            if self.chat.panel.get("conversation_mode") == "team":
                return False, "Use the orchestrator or switch to direct chat for this action."
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            if not any(m["role"] in config.AGENT_IDS + self._seat_ids() and m["kind"] in ("msg", "compare") for m in self.chat.messages):
                return False, "Nothing to sum up yet."
            candidate = dict(self.cfg, summary_agent=aid)
            try:
                config.atomic_write_json(config.CONFIG_PATH, candidate)
            except OSError:
                return False, "Could not save settings. Check available storage and retry."
            self.cfg = candidate
            self._claim()
            chat = self.chat
        self._bump_state("state", {"chat_id": chat.id, "busy": True})
        self._spawn(chat, self._summary, aid)
        return True, ""

    def _summary(self, chat, aid):
        self._set_job(f"Summing up · {config.AGENT_META[aid]['name']}")
        res, meta, partial = self._run_agent(chat, aid, list(chat.messages), "summary", config.SUMMARY_SETTINGS, allow_resume=False)
        meta["turn"] = "summary"
        with self.state_lock:
            if self.runner.cancel.is_set() and not res.get("ok"):
                if partial:
                    chat.add(aid, partial, kind="summary", meta=dict(meta, stopped=True))
                return
            if res.get("ok"):
                chat.add(aid, res["text"], kind="summary", meta=meta)
            else:
                chat.add(aid, res.get("error") or "Unknown error", kind="error", meta=meta)
        self._bump_state("state", {"chat_id": chat.id})

    # Retry one AI's message, optionally with another model / effort
    def start_retry(self, seq, model=None, effort=None):
        with self.state_lock:
            if self.chat.panel.get("conversation_mode") == "team":
                return False, "Use the orchestrator or switch to direct chat for this action."
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            m = self.chat.find(seq)
            if not m or m.get("role") not in config.AGENT_IDS + self._seat_ids() + self.agent_registry.chat_ids() or m.get("kind") not in ("msg", "error", "pass", "summary"):
                return False, "That message can't be retried."
            if config.is_optional_agent(m["role"]):
                if self.chat.panel.get("full") or effort or (model and model != self.agent_registry.approved[m["role"]]):
                    return False, "ACP retries require restricted mode and the pinned model."
            if (m.get("meta") or {}).get("team_run"):
                return False, "Send a new request to rerun the team workflow."
            previous_meta = copy.deepcopy(m.get("meta", {}))
            m.setdefault("meta", {})["retrying"] = True
            self.chat.rev += 1
            try:
                self.chat.save()
            except OSError:
                m["meta"] = previous_meta
                self.chat.rev -= 1
                return False, "Could not save retry state. Check available storage and retry."
            self._claim()
            chat = self.chat
        over = {}
        if model is not None:
            over["model"] = str(model).strip()[:120]
        if effort is not None:
            over["effort"] = str(effort).strip()[:20]
        self._bump_state("state", {"chat_id": chat.id, "busy": True})
        self._spawn(chat, self._retry, seq, over)
        return True, ""

    def _retry(self, chat, seq, over):
        m = chat.find(seq)
        aid = m["role"]
        kind = (m.get("meta") or {}).get("turn") or ("summary" if m["kind"] == "summary" else "reply")
        if kind == "summary":
            over = dict(over, **config.SUMMARY_SETTINGS)
        history = [x for x in chat.messages if x["seq"] < seq]
        self._set_job(f"Retrying {self._agent_meta().get(aid, {}).get('name', aid)}")
        try:
            res, meta, _partial = self._run_agent(chat, aid, history, kind, over, allow_resume=False)
        except Exception:
            with self.state_lock:
                m.setdefault("meta", {}).pop("retrying", None)
                chat.rev += 1
                chat.save()
            raise
        meta["turn"] = kind
        patch_artifact = res.get("patch_artifact") if isinstance(res.get("patch_artifact"), dict) else None
        patch_attached = None
        with self.state_lock:
            m.setdefault("meta", {}).pop("retrying", None)
            if self.runner.cancel.is_set() and not res.get("ok"):
                chat.rev += 1          # stopped: keep the old reply
                chat.save()
                self._files_note(chat, aid, res, "stopped")
                return
            prev = {"text": m.get("text", ""), "kind": m.get("kind"), "meta": dict(m.get("meta") or {})}
            versions = m.setdefault("versions", [])
            versions.append(prev)
            if res.get("ok"):
                if kind != "summary" and is_pass(res["text"]):
                    m["text"], m["kind"] = "", "pass"
                else:
                    m["text"], m["kind"] = res["text"], ("summary" if kind == "summary" else "msg")
                    if patch_artifact and patch_artifact.get("id"):
                        meta["patch_id"] = patch_artifact["id"]
                        m["patch_id"] = patch_artifact["id"]
                        chat.patches.append(patch_artifact)
                        patch_attached = patch_artifact
            else:
                m["text"], m["kind"] = res.get("error") or "Unknown error", "error"
            m["meta"] = dict(meta, retry=len(versions))
            m["ts"] = time.time()
            chat.rev += 1
            chat.save()
            self._files_note(chat, aid, res, "ok" if res.get("ok") else "error")
        if res.get("ok") and m.get("kind") == "msg":
            self._save_final_output(chat, m)
        if patch_attached is not None:
            self._bump_state("patch", {"chat_id": chat.id, "patch_id": patch_attached["id"], "status": patch_attached.get("status", "pending_approval")})
        self._bump_state("state", {"chat_id": chat.id})

    # Blind A/B test: one AI, two settings, answers shown unlabeled
    def start_compare(self, text, attachment_ids, kids, aid, a, b):
        if aid not in config.AGENT_IDS:
            return False, "Pick GPT, Gemini or Claude."
        variants = []
        for v in (a, b):
            v = v if isinstance(v, dict) else {}
            variants.append({"model": str(v.get("model") or "").strip()[:120],
                             "effort": str(v.get("effort") or "").strip()[:20]})
        if variants[0] == variants[1]:
            return False, "Pick two different settings to compare."
        with self.state_lock:
            if self.chat.panel.get("conversation_mode") == "team":
                return False, "Use the orchestrator or switch to direct chat for this action."
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            atts = self._take_attachments(attachment_ids)
            if atts is None:
                return False, "An attachment is missing or belongs to another thread. Attach it again."
            if not text.strip() and not atts:
                return False, "Write the question to test in the message box first."
            try:
                self._add_user(text, atts, meta={"blind_test": aid, "kids_mode": kids if kids in ("auto", "on", "off") else "auto"})
            except OSError:
                return False, "Could not save the message. Check available storage and retry."
            self._claim()
            chat = self.chat
        self._bump_state("state", {"chat_id": chat.id, "busy": True})
        self._spawn(chat, self._compare, aid, variants)
        return True, ""

    def _compare(self, chat, aid, variants):
        history = list(chat.messages)
        name = config.AGENT_META[aid]["name"]
        results = []
        for i, v in enumerate(variants):
            if self.runner.cancel.is_set():
                break
            self._set_job(f"Blind test · {name} · answer {i + 1} of 2")
            # read-only on purpose: running the same request twice with Full access or Approve-Writes could do things twice
            res, meta, partial = self._run_agent(chat, aid, history, "reply", dict(v, full=False, access_mode="read_only"), allow_resume=False)
            ok = bool(res.get("ok"))
            results.append({"label": "AB"[i], "model": v["model"], "effort": v["effort"], "ok": ok,
                            "text": (res.get("text") if ok else (partial or res.get("error") or "Unknown error")) or "",
                            "secs": meta.get("secs"), "used_model": meta.get("model") or ""})
        if len(results) < 2:
            return       # stopped part-way; _spawn notes it
        order = [0, 1]
        random.SystemRandom().shuffle(order)
        with self.state_lock:
            chat.add(aid, "", kind="compare", meta={"variants": results, "order": order, "vote": None,
                                                     "mode": chat.panel["agents"][aid]["mode"], "turn": "reply"})
        self._bump_state("state", {"chat_id": chat.id})

    def vote(self, seq, pick):
        with self.state_lock:
            m = self.chat.find(seq)
            if not m or m.get("kind") != "compare":
                return False, "That isn't a blind test."
            meta = m.setdefault("meta", {})
            if meta.get("vote") is not None:
                return False, "You already picked."
            order = meta.get("order") or [0, 1]
            if str(pick) in ("1", "2"):
                meta["vote"] = order[int(pick) - 1]
            elif pick == "tie":
                meta["vote"] = "tie"
            else:
                return False, "Pick 1, 2 or tie."
            self.chat.rev += 1
            self.chat.save()
            cid = self.chat.id
            record = {"ts": time.time(), "chat": cid, "seq": seq, "aid": m["role"], "winner": meta["vote"],
                      "variants": [{k: v.get(k) for k in ("model", "effort", "used_model", "secs", "ok")}
                                   for v in meta.get("variants") or []]}
        self._bump_state("state", {"chat_id": cid})
        with self.stats_lock:
            try:
                rows = json.loads(config.BLINDTESTS_PATH.read_text(encoding="utf-8"))
                rows = rows if isinstance(rows, list) else []
            except (OSError, ValueError):
                rows = []
            rows.append(record)
            config.atomic_write_json(config.BLINDTESTS_PATH, rows)
        return True, ""

    # Long threads: fold messages that no longer fit the history window into a running summary
    def update_memo_later(self, chat):
        if chat.panel.get("conversation_mode") == "team":
            return
        aid = self.cfg.get("memo_agent") or "off"
        if chat.panel.get("conversation_mode") == "direct" and not chat.panel["agents"].get(aid,{}).get("enabled"):
            return
        if aid not in config.AGENT_IDS or self.memo_busy:
            return
        # No unexpected subscription calls from ACP threads.
        if any(config.is_optional_agent(a) and v.get("enabled") for a, v in chat.panel["agents"].items()) or any(
                config.is_optional_agent(m.get("role", "")) for m in chat.messages):
            return
        user = self.cfg.get("user_name") or "the user"
        with self.state_lock:
            backlog = memo_backlog(chat.messages, user, int(self.cfg.get("history_chars") or 16000), chat.id, chat.memo)
        take, size = [], 0
        for m in backlog:                      # oldest first, at most MEMO_MAX_INPUT per update
            block = _hist_block(m, user, chat.id)[0]
            if take and size + len(block) > config.MEMO_MAX_INPUT:
                break
            take.append((m["seq"], block))
            size += len(block) + 2
        if size < config.MEMO_MIN_BACKLOG:
            return
        if self.memo_backoff.should_skip(chat.id, take[-1][0]):
            return
        self.memo_busy = True
        threading.Thread(target=self._memo, args=(chat.id, aid, take), daemon=True).start()

    def _memo(self, chat_id, aid, take):
        try:
            binp = resolve_bin(aid, self.cfg)
            if not binp:
                return
            user = self.cfg.get("user_name") or "the user"
            with self.state_lock:
                src = self.chat if self.chat.id == chat_id else Chat.load(chat_id)
                if not src:
                    return
                panel = copy.deepcopy(src.panel)
                old = (src.memo or {}).get("text") or ""
            rules, convo = memo_prompt(user, old, "\n\n".join(b for _, b in take), chat_id=chat_id)
            memo_model = str(self.cfg.get("memo_model") or "").strip()[:120]
            sel = dict(panel["agents"][aid], aid=aid, mode="normal", web=False, full=False, effort="low")
            if memo_model:
                sel["model"] = memo_model
            timeout = int(self.cfg.get("timeout_sec") or 300)
            nothing = {"images": [], "dirs": []}
            prompt_chars = len(rules or "") + len(convo or "")
            t_call = time.monotonic()
            r = catalog.RUNNERS[aid](self.bg_runner, binp, sel, config.WORK_DIR, rules, convo, timeout, QuietDraft(), nothing)
            used_model = (r.get("meta") or {}).get("model") or sel.get("model") or ""
            self._record_usage(
                aid, chat_id=chat_id, model=used_model, stage="memo", kind="memo",
                duration_ms=(time.monotonic() - t_call) * 1000.0,
                prompt_chars=prompt_chars, response_chars=len(r.get("text") or ""),
                ok=bool(r.get("ok")), error="" if r.get("ok") else str(r.get("error") or ""),
            )
            if not r.get("ok") and is_effort_rejected_error(r.get("error"), timed_out=bool(r.get("timed_out"))):  # retry default effort only if rejected
                sel["effort"] = ""
                t_call = time.monotonic()
                r = catalog.RUNNERS[aid](self.bg_runner, binp, sel, config.WORK_DIR, rules, convo, timeout, QuietDraft(), nothing)
                used_model = (r.get("meta") or {}).get("model") or sel.get("model") or ""
                self._record_usage(
                    aid, chat_id=chat_id, model=used_model, stage="memo", kind="memo",
                    duration_ms=(time.monotonic() - t_call) * 1000.0,
                    prompt_chars=prompt_chars, response_chars=len(r.get("text") or ""),
                    ok=bool(r.get("ok")), error="" if r.get("ok") else str(r.get("error") or ""),
                )
            text = (r.get("text") or "").strip() if r.get("ok") else ""
            if not r.get("ok"):
                self.memo_backoff.record_failure(chat_id, take[-1][0])
                return
            if not text or is_pass(text):
                self.memo_backoff.record_failure(chat_id, take[-1][0])
                return
            with self.state_lock:
                # save into whichever object holds this thread now (it may have been reopened meanwhile)
                dst = self.chat if self.chat.id == chat_id else Chat.load(chat_id)
                if dst:
                    dst.memo = {"upto": take[-1][0], "text": text[:8000], "by": aid, "ts": time.time()}
                    dst.save()
                    self.memo_backoff.record_success(chat_id)
        finally:
            self.memo_busy = False

    def stop(self):
        with self.state_lock:
            cid = self.chat.id
            self.queued_messages = [q for q in self.queued_messages if q["chat_id"] != cid]
            if self.busy:
                self.runner.stop_all()
        self._bump_state("state", {"chat_id": cid})

    def skip(self, aid=None):
        """Skip only the currently running agent turn and advance to the next agent."""
        with self.state_lock:
            if not self.busy:
                return False
            target = str(aid or "").strip() or (self.typing[0] if self.typing else "")
            if target:
                self.skipped_aids.add(target)
            runner_aid = target or None
        self.runner.skip_current(runner_aid)
        return True

    # -- per-thread lineup
    def update_panel(self, body):
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Stop the current turn before changing agent permissions.")
            p = self._normalize_panel(self.chat.panel)
            if "conversation_mode" in body:
                candidate = self._configure_conversation(p, body)
                old_panel = self.chat.panel
                self.chat.panel = candidate
                try:
                    self.chat.save()
                except OSError:
                    self.chat.panel = old_panel
                    raise
                cid = self.chat.id
                self._bump_state("state", {"chat_id": cid})
                return candidate
            native_ids = config.AGENT_IDS + self._seat_ids()
            ids = native_ids + self.agent_registry.chat_ids()
            if isinstance(body.get("order"), list) and all(isinstance(a, str) for a in body["order"]) and sorted(body["order"]) == sorted(ids):
                p["order"] = body["order"]
            for a in native_ids:
                src = (body.get("agents") or {}).get(a)
                if isinstance(src, dict):
                    for k in ("enabled", "model", "effort", "mode", "web", "full_web"):
                        if k in src:
                            p["agents"][a][k] = src[k]
            optional = body.get("agents") or {}
            for a in self.agent_registry.chat_ids():
                src = optional.get(a)
                if isinstance(src, dict) and "enabled" in src:
                    p["agents"][a]["enabled"] = src["enabled"] is True
            if "leader" in body:
                leader = str(body.get("leader") or "").strip()
                if not leader:
                    p.pop("leader", None)
                elif leader in ids:
                    p["leader"] = leader
                    if p.get("conversation_mode") == "team" and isinstance(p.get("team"), dict) and p["agents"][leader].get("enabled"):
                        p["team"]["orchestrator"] = leader
                else:
                    raise RuntimeError("Selected leader is not in this thread's lineup.")
            if "dispatch_mode" in body:
                dm = str(body.get("dispatch_mode") or "").strip().lower()
                if not dm:
                    p.pop("dispatch_mode", None)
                elif dm in _DISPATCH_MODES:
                    p["dispatch_mode"] = dm
                else:
                    raise RuntimeError("dispatch_mode must be 'all' or 'leader'.")
            if "cli_resume" in body:
                if body.get("cli_resume") is None:
                    p.pop("cli_resume", None)
                else:
                    p["cli_resume"] = bool(body.get("cli_resume"))
            if "workdir" in body:
                p["workdir"] = body["workdir"]
            if "access_mode" in body or "access" in body:
                raw_am = body.get("access_mode") if "access_mode" in body else body.get("access")
                am = str(raw_am or "").strip().lower()
                if am not in _ACCESS_MODES:
                    raise ValueError("access_mode must be 'read_only', 'approve_writes', or 'full'.")
                new_full = (am == "full")
                if new_full != p["full"]:
                    req_agents = body.get("agents") if isinstance(body.get("agents"), dict) else {}
                    def_web = bool(self.cfg.get("default_full_web", False))
                    for a in native_ids:
                        explicit_fw = isinstance(req_agents.get(a), dict) and "full_web" in req_agents[a]
                        if not explicit_fw:
                            p["agents"][a]["full_web"] = def_web if new_full else False
                p["full"] = new_full
                p["access_mode"] = am
            elif "full" in body:
                new_full = body["full"] is True
                if new_full != p["full"]:
                    req_agents = body.get("agents") if isinstance(body.get("agents"), dict) else {}
                    def_web = bool(self.cfg.get("default_full_web", False))
                    for a in native_ids:
                        explicit_fw = isinstance(req_agents.get(a), dict) and "full_web" in req_agents[a]
                        if not explicit_fw:
                            p["agents"][a]["full_web"] = def_web if new_full else False
                p["full"] = new_full
                p["access_mode"] = "full" if new_full else "read_only"
            if p.get("conversation_mode") == "team":
                try:
                    validate_team(p["team"],[a for a,v in p["agents"].items() if v["enabled"]],self._team_family)
                except ValueError as exc:
                    raise RuntimeError(str(exc)) from exc
            if p["full"] and any(p["agents"][a].get("enabled") for a in self.agent_registry.chat_ids()):
                raise RuntimeError("Turn off ACP agents before enabling Full access.")
            old_panel = self.chat.panel
            self.chat.panel = self._normalize_panel(p)
            try:
                self.chat.save()
            except OSError:
                self.chat.panel = old_panel
                raise
            self._bump_state("state", {"chat_id": self.chat.id})
            return self.chat.panel

    def update_chat_settings(self, body):
        """Persist per-chat settings (dispatch_mode, cli_resume, access_mode, leader, etc.) on the current thread."""
        if not isinstance(body, dict):
            raise RuntimeError("Settings payload must be an object.")
        return self.update_panel(body)

    def _execute_auto_compose(self, leader, base, binp, sel, task, conv_mode, source_chat_id):
        rules = (
            "You are a Team Leader assembling specialist AI CLI seats for a specific job.\n"
            "Available base CLIs: gpt (Codex), gemini (Antigravity), claude (Claude Code).\n"
            "Return ONLY one valid JSON object (no prose outside JSON) with this exact shape:\n"
            '{"rationale":"1-sentence reason for this lineup",'
            '"seats":[{"base":"gpt|gemini|claude","name":"Short Seat Name","role":"Specific role instructions (1-2 sentences)"}]}\n'
            "Include 1 to 4 specialist seats tailored to the job (do not include yourself as a duplicate seat)."
        )
        prompt = f"Job / Task:\n{task}\n\nReturn the JSON team plan now."
        prompt_chars = len(rules) + len(prompt)
        t_call = time.monotonic()
        try:
            res = catalog.RUNNERS[base](
                self.runner, binp, sel, config.WORK_DIR, rules, prompt,
                min(int(self.cfg.get("timeout_sec") or 120), 120),
                QuietDraft(), {"images": [], "dirs": []},
            )
        except Exception as exc:
            self._record_usage(
                leader, chat_id=source_chat_id, model=sel.get("model") or "", stage="auto_compose", kind="auto_compose",
                duration_ms=(time.monotonic() - t_call) * 1000.0,
                prompt_chars=prompt_chars, response_chars=0, ok=False, error=str(exc),
            )
            raise
        used_model = (res.get("meta") or {}).get("model") or sel.get("model") or ""
        call_ok = bool(res.get("ok")) and not self.runner.cancel.is_set()
        call_err = "" if call_ok else ("cancelled" if self.runner.cancel.is_set() else str(res.get("error") or ""))
        self._record_usage(
            leader, chat_id=source_chat_id, model=used_model, stage="auto_compose", kind="auto_compose",
            duration_ms=(time.monotonic() - t_call) * 1000.0,
            prompt_chars=prompt_chars, response_chars=len(res.get("text") or ""),
            ok=call_ok, error=call_err,
        )
        if not res.get("ok"):
            raise ValueError(f"Leader could not propose a team: {res.get('error') or 'no output'}")
        from aigc.chat.team import parse_obj
        raw_text = (res.get("text") or "").strip()
        try:
            plan = parse_obj(raw_text)
        except ValueError:
            # Try extracting a JSON object if the model wrapped it with brief text
            m = re.search(r"\{[\s\S]*\}", raw_text)
            if not m:
                raise ValueError("Leader did not return a valid JSON team plan.")
            plan = parse_obj(m.group(0))
        raw_seats = plan.get("seats")
        if not isinstance(raw_seats, list) or not raw_seats:
            raise ValueError("Leader returned no specialist seats.")
        rationale = str(plan.get("rationale") or "").strip()[:400]
        validated = []
        for item in raw_seats[:4]:
            if not isinstance(item, dict):
                continue
            sb = str(item.get("base") or "").strip().lower()
            if sb not in config.AGENT_IDS:
                continue
            sname = str(item.get("name") or "").strip()[:80]
            srole = str(item.get("role") or "").strip()[:1000]
            if not sname:
                sname = f"{config.AGENT_META[sb]['name']} Specialist"
            validated.append({"base": sb, "name": sname, "role": srole})
        if not validated:
            raise ValueError("Leader returned no valid seats (base must be gpt, gemini, or claude).")

        with self.state_lock:
            if self.runner.cancel.is_set():
                raise RuntimeError("Auto-compose cancelled.")
            old_seats = copy.deepcopy(self.cfg.get("seats") or {})
            seats = copy.deepcopy(old_seats)
            created = []
            seen_ids = {leader}
            for item in validated:
                existing_id = next(
                    (k for k, v in seats.items() if v["base"] == item["base"] and v["name"].lower() == item["name"].lower()),
                    None,
                )
                if existing_id:
                    if existing_id in seen_ids:
                        continue
                    seats[existing_id] = dict(seats[existing_id], role=item["role"] or seats[existing_id].get("role", ""))
                    seen_ids.add(existing_id)
                    created.append(dict(seats[existing_id], id=existing_id))
                else:
                    if len(seats) >= 64:
                        break
                    slug = re.sub(r"[^a-z0-9]+", "-", item["name"].lower()).strip("-")[:20]
                    cand = f"seat-{item['base']}-{slug}" if slug else ""
                    if not cand or cand in seats or cand in seen_ids or not config.is_seat_agent(cand):
                        n = 1
                        while f"seat-{item['base']}-{n}" in seats or f"seat-{item['base']}-{n}" in seen_ids:
                            n += 1
                        cand = f"seat-{item['base']}-{n}"
                    seats[cand] = {
                        "base": item["base"],
                        "name": item["name"],
                        "model": "",
                        "effort": "",
                        "mode": "normal",
                        "role": item["role"],
                    }
                    seen_ids.add(cand)
                    created.append(dict(seats[cand], id=cand))
            if not created:
                raise ValueError("Could not allocate specialist seats (64-seat limit reached or duplicates skipped).")
            seat_ids = [c["id"] for c in created]
            participants = [leader] + seat_ids
            team_cfg = {
                "orchestrator": leader,
                "coordinator": leader,
                "executors": seat_ids,
                "verifier": "",
                "policy": "adaptive",
            }
            self.cfg["seats"] = seats
            try:
                c = Chat()
                c.goal = config.clean_brief(task)
                c.panel = self._configure_conversation(c.panel, {
                    "conversation_mode": conv_mode,
                    "participants": participants,
                    "leader": leader,
                    "team": team_cfg,
                })
                meta_now = self._agent_meta()
                lead_name = meta_now.get(leader, {}).get("name", leader)
                lines = [f"Leader {lead_name} assembled {len(created)} specialist seat(s) for this task:"]
                if rationale:
                    lines.append(rationale)
                for c_seat in created:
                    lines.append(f"- {c_seat['name']} ({c_seat['base'].upper()}): {c_seat['role'] or 'Specialist'}")
                c.add("system", "\n".join(lines), kind="system")
                self.save_cfg()
                c.save()
                self.set_current(c)
            except Exception:
                self.cfg["seats"] = old_seats
                raise
            return {
                "ok": True,
                "chat_id": c.id,
                "leader": leader,
                "rationale": rationale,
                "seats": created,
                "panel": c.panel,
                "meta": meta_now,
            }

    def auto_compose_team(self, body, async_mode=None):
        """Ask the chosen Leader CLI to design and create a specialist team for a task."""
        use_async = (body.get("async") is True) if async_mode is None else bool(async_mode)
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Stop the current turn before auto-composing a team.")
            leader = str(body.get("leader") or "").strip()
            base = config.base_cli(leader)
            if not base or (leader not in config.AGENT_IDS and leader not in (self.cfg.get("seats") or {})):
                raise ValueError("Choose an existing native CLI or seat as Leader.")
            task = str(body.get("task") or "").strip()
            if not task or len(task) > 4000:
                raise ValueError("Describe the job or task (1 to 4000 characters).")
            conv_mode = "team" if body.get("conversation_mode") == "team" else "direct"
            binp = resolve_bin(base, self.cfg)
            if not binp:
                raise ValueError(f"`{config.AGENT_META[base]['cli']}` not found on PATH.")
            panel_snap = copy.deepcopy(self.chat.panel)
            sel = dict(panel_snap["agents"].get(leader, {"model": "", "effort": "", "mode": "normal", "web": False}),
                       aid=leader, effort="low", mode="normal", web=False, full=False, full_web=False)
            self._claim()
            job_text = f"Leader ({self._agent_meta().get(leader, {}).get('name', leader)}) building team"
            self.job = job_text
            chat = self.chat
            source_chat_id = chat.id

        if use_async:
            def _worker(_target_chat):
                try:
                    self._execute_auto_compose(leader, base, binp, sel, task, conv_mode, source_chat_id)
                except Exception:
                    if self.runner.cancel.is_set():
                        return
                    raise

            self._spawn(chat, _worker)
            return {
                "ok": True,
                "accepted": True,
                "async": True,
                "busy": True,
                "job": job_text,
                "leader": leader,
                "conversation_mode": conv_mode,
            }

        try:
            return self._execute_auto_compose(leader, base, binp, sel, task, conv_mode, source_chat_id)
        finally:
            with self.state_lock:
                self._release_job()

    def add_seat(self, body):
        """Add a custom CLI seat backed by gpt, gemini, or claude."""
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Stop the current turn before adding a seat.")
            base = str(body.get("base") or "").strip().lower()
            if base not in config.AGENT_IDS:
                raise ValueError("Choose base CLI: gpt, gemini, or claude.")
            seats = dict(self.cfg.get("seats") or {})
            if len(seats) >= 64:
                raise ValueError("Maximum of 64 custom seats reached.")
            raw_id = str(body.get("id") or "").strip().lower()
            if raw_id:
                if not config.is_seat_agent(raw_id) or config.base_cli(raw_id) != base:
                    raise ValueError(f"Seat id must match seat-{base}-<slug>.")
                if raw_id in seats:
                    raise ValueError(f"Seat {raw_id} already exists.")
                sid = raw_id
            else:
                n = 1
                while f"seat-{base}-{n}" in seats:
                    n += 1
                sid = f"seat-{base}-{n}"
            name = str(body.get("name") or "").strip()[:80] or f"{config.AGENT_META[base]['name']} #{sid.rsplit('-', 1)[-1]}"
            seat = {
                "base": base,
                "name": name,
                "model": str(body.get("model") or "").strip()[:120],
                "effort": str(body.get("effort") or "").strip()[:32],
                "mode": "cli" if body.get("mode") == "cli" else "normal",
                "role": str(body.get("role") or "").strip()[:1000],
            }
            old_seats = dict(self.cfg.get("seats") or {})
            seats[sid] = seat
            self.cfg["seats"] = seats
            try:
                self.save_cfg()
            except OSError:
                self.cfg["seats"] = old_seats
                raise
            p = self._normalize_panel(self.chat.panel)
            p["agents"][sid] = {"enabled": True, "model": seat["model"], "effort": seat["effort"],
                                "mode": seat["mode"], "web": True, "full_web": False}
            if body.get("make_leader") is True:
                p["leader"] = sid
                if p.get("conversation_mode") == "team" and isinstance(p.get("team"), dict):
                    p["team"]["orchestrator"] = sid
            self.chat.panel = p
            self.chat.save()
            return {"ok": True, "seat": dict(seat, id=sid), "panel": self.chat.panel, "meta": self._agent_meta()}

    def remove_seat(self, seat_id):
        """Remove a custom CLI seat while preserving historical chat messages."""
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Stop the current turn before removing a seat.")
            sid = str(seat_id or "").strip()
            seats = dict(self.cfg.get("seats") or {})
            if sid not in seats:
                raise ValueError("Seat not found.")
            old_seats = dict(seats)
            seats.pop(sid)
            self.cfg["seats"] = seats
            try:
                self.save_cfg()
            except OSError:
                self.cfg["seats"] = old_seats
                raise
            self.chat.panel = self._normalize_panel(self.chat.panel)
            self.chat.save()
            return {"ok": True, "panel": self.chat.panel, "meta": self._agent_meta()}

    def approve_agent(self, body):
        """Approve or register a local agent route and refresh the active panel."""
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Stop the current turn before modifying agent routes.")
            entry = self.agent_registry.approve_route(
                body.get("id") or body.get("route_id") or "",
                harness=body.get("harness") or "",
                name=body.get("name") or "",
                model=body.get("model") or "",
                pool=body.get("pool") or "",
                chat_enabled=body.get("chat_enabled", True),
                reviewer_enabled=body.get("reviewer_enabled", False),
            )
            self.chat.panel = self._normalize_panel(self.chat.panel)
            return {
                "ok": True,
                "agent": entry,
                "agent_inventory": self.agent_registry.inventory(),
                "panel": self.chat.panel,
            }

    def revoke_agent(self, route_id):
        """Revoke an approved agent route while preserving chat history."""
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Stop the current turn before modifying agent routes.")
            self.agent_registry.revoke_route(route_id)
            old_panel = self.chat.panel
            new_panel = self._normalize_panel(old_panel)
            self.chat.panel = new_panel
            if new_panel != old_panel:
                self.chat.save()
            return {
                "ok": True,
                "agent_inventory": self.agent_registry.inventory(),
                "panel": self.chat.panel,
            }

    def update_brief(self, body):
        """Set this thread's Goal and/or Steering (empty string clears)."""
        with self.state_lock:
            if "goal" in body:
                self.chat.goal = config.clean_brief(body["goal"])
            if "steering" in body:
                self.chat.steering = config.clean_brief(body["steering"])
            self.chat.save()
            res = {"goal": self.chat.goal, "steering": self.chat.steering}
            cid = self.chat.id
        self._bump_state("state", {"chat_id": cid})
        return res

    # -- Approve-Writes typed PatchArtifact lifecycle
    def list_patches(self) -> List[Dict[str, Any]]:
        """Return serialized PatchArtifact cards for the active chat."""
        with self.state_lock:
            return [copy.deepcopy(p) for p in (self.chat.patches or []) if isinstance(p, dict)]

    def apply_patch(self, patch_id: Any, expected_sha256: Any) -> Dict[str, Any]:
        """Fail-closed apply of a pending PatchArtifact card after verifying expected_sha256."""
        pid = str(patch_id or "").strip()
        sha = str(expected_sha256 or "").strip()
        if not pid:
            raise ValueError("patch_id is required.")
        if not sha:
            raise ValueError("expected_sha256 is required.")

        from aigc.verification.diff_review import PatchArtifact

        with self._patch_lock:
            with self.state_lock:
                if self.busy:
                    raise RuntimeError("Stop the current turn before applying a patch.")
                chat = self.chat
                chat_id = chat.id
                raw = next(
                    (p for p in (chat.patches or []) if isinstance(p, dict) and p.get("id") == pid),
                    None,
                )
                if raw is None:
                    raise LookupError(f"Patch not found: {pid}")
                artifact = PatchArtifact.from_dict(raw)
                if not artifact.can_apply():
                    raise RuntimeError(f"Patch {pid} cannot be applied (status={artifact.status}).")
                if not hmac.compare_digest(artifact.patch_sha256, sha):
                    raise RuntimeError(f"Patch SHA-256 mismatch for {pid}; refusing to apply.")
                repo_dir = artifact.repo_dir
                worktree_dir = artifact.worktree_dir
                base_commit = artifact.base_commit
                session_id = artifact.session_id

            try:
                self.worktrees.apply_worktree_patch(
                    repo_dir,
                    worktree_dir,
                    base_commit,
                    expected_sha256=sha,
                )
            except (WorktreeError, ValueError) as exc:
                raise RuntimeError(str(exc)) from exc

            try:
                self.worktrees.discard_worktree(repo_dir, worktree_dir, session_id=session_id)
            except Exception:
                pass

            with self.state_lock:
                artifact.transition("applied")
                updated = artifact.to_dict()
                for idx, item in enumerate(chat.patches):
                    if isinstance(item, dict) and item.get("id") == pid:
                        chat.patches[idx] = updated
                        break
                chat.rev += 1
                chat.save()

        self._bump_state("patch", {"chat_id": chat_id, "patch_id": pid, "status": "applied"})
        self._bump_state("state", {"chat_id": chat_id})
        return updated

    def reject_patch(self, patch_id: Any) -> Dict[str, Any]:
        """Reject a pending PatchArtifact card and discard its isolated worktree."""
        pid = str(patch_id or "").strip()
        if not pid:
            raise ValueError("patch_id is required.")

        from aigc.verification.diff_review import PatchArtifact

        with self._patch_lock:
            with self.state_lock:
                if self.busy:
                    raise RuntimeError("Stop the current turn before rejecting a patch.")
                chat = self.chat
                chat_id = chat.id
                raw = next(
                    (p for p in (chat.patches or []) if isinstance(p, dict) and p.get("id") == pid),
                    None,
                )
                if raw is None:
                    raise LookupError(f"Patch not found: {pid}")
                artifact = PatchArtifact.from_dict(raw)
                if artifact.status not in ("pending_approval", "approved"):
                    raise RuntimeError(f"Patch {pid} cannot be rejected (status={artifact.status}).")
                repo_dir = artifact.repo_dir
                worktree_dir = artifact.worktree_dir
                session_id = artifact.session_id

            try:
                self.worktrees.discard_worktree(repo_dir, worktree_dir, session_id=session_id)
            except Exception:
                pass

            with self.state_lock:
                artifact.transition("rejected")
                updated = artifact.to_dict()
                for idx, item in enumerate(chat.patches):
                    if isinstance(item, dict) and item.get("id") == pid:
                        chat.patches[idx] = updated
                        break
                chat.rev += 1
                chat.save()

        self._bump_state("patch", {"chat_id": chat_id, "patch_id": pid, "status": "rejected"})
        self._bump_state("state", {"chat_id": chat_id})
        return updated

    # -- background checks
    def check_health(self):
        if self.health_busy:
            return
        self.health_busy = True

        def work():
            out = {}
            for aid in config.AGENT_IDS:
                b = resolve_bin(aid, self.cfg)
                info = {"bin": b, "version": None, "auth": None, "auth_ok": None}
                if b:
                    try:
                        r = quick_run(aid, [b, "--version"], timeout=30)
                        txt = (r.stdout or r.stderr).strip()
                        info["version"] = txt.splitlines()[-1] if txt else None
                    except (OSError, subprocess.TimeoutExpired) as e:
                        info["version"] = f"error: {e}"
                    try:
                        if aid == "gpt":
                            r = quick_run(aid, [b, "login", "status"], timeout=30)
                            info["auth"] = tail((r.stdout or "") + "\n" + (r.stderr or ""), 2).replace("\n", " ").strip()
                            info["auth_ok"] = r.returncode == 0
                        elif aid == "claude":
                            r = quick_run(aid, [b, "auth", "status", "--json"], timeout=30)
                            d = json.loads(r.stdout)
                            parts = [f"loggedIn={d.get('loggedIn')}", f"authMethod={d.get('authMethod')}"]
                            for k in ("subscriptionType", "email"):
                                if d.get(k):
                                    parts.append(f"{k}={d.get(k)}")
                            info["auth"] = ", ".join(parts)
                            info["auth_ok"] = bool(d.get("loggedIn"))
                        else:
                            info["auth"] = "checked on first reply (agy's headless docs list no status command)"
                    except (OSError, subprocess.TimeoutExpired, ValueError) as e:
                        info["auth"] = f"could not read status: {e}"
                out[aid] = info
            self.health = out
            self.health_busy = False

        threading.Thread(target=work, daemon=True).start()

    def refresh_models(self):
        if self.models_busy:
            return
        self.models_busy = True

        def work():
            try:
                self.models = catalog.fetch_models(self.cfg)
            finally:
                self.models_busy = False

        threading.Thread(target=work, daemon=True).start()

    # -- views
    def state(self, since):
        with self.state_lock:
            c = self.chat
            msgs = [m for m in c.messages if m["seq"] > since]
            queued = [{"id": q["id"], "text": q["text"][:140], "count": len(q["atts"])}
                      for q in self.queued_messages if q["chat_id"] == c.id]
            return {"chat_id": c.id, "title": c.title, "seq": c.seq, "rev": c.rev, "messages": msgs,
                    "busy": self.busy, "job": self.job, "typing": list(self.typing), "panel": c.panel,
                    "memo": bool((c.memo or {}).get("text")), "goal": c.goal, "steering": c.steering,
                    "queued": queued,
                    "team_board": copy.deepcopy(c.team_board) if isinstance(c.team_board, dict) else None,
                    "patches": [copy.deepcopy(p) for p in (c.patches or []) if isinstance(p, dict)],
                    "drafts": {a: {"text": d["text"], "status": d["status"],
                                   "thinking": d.get("thinking", ""), "steps": list(d.get("steps") or []),
                                   "secs": round(time.time() - d["since"])}
                               for a, d in self.drafts.items()}}

    # -- uploads
    def save_upload(self, name, data: bytes):
        with self.state_lock:
            chat_id = self.chat.id
        uid = uuid.uuid4().hex[:12]
        safe = re.sub(r"[^\w.\-]+", "_", os.path.basename(name or "file")).strip("._")[-80:] or "file"
        d = chat_upload_dir(chat_id)
        d.mkdir(parents=True, exist_ok=True)
        path = d / f"{uid}-{safe}"
        path.write_bytes(data)
        kind, mime = sniff(path)
        meta = {"id": uid, "name": (name or safe)[:120], "kind": kind, "mime": mime, "size": len(data),
                "file": path.name, "chat": chat_id}
        if kind == "pdf":
            threading.Thread(target=extract_pdf_text, args=(path,), daemon=True).start()   # warm the text cache
        with self.state_lock:
            self.pending_uploads[uid] = meta
        return {k: meta[k] for k in ("id", "name", "kind", "size")}

    def find_attachment(self, chat_id, uid):
        with self.state_lock:
            a = self.pending_uploads.get(uid)
            if a and a["chat"] == chat_id:
                return a
            chat = self.chat if self.chat.id == chat_id else None
        chat = chat or Chat.load(chat_id)
        for m in (chat.messages if chat else []):
            for a in m.get("attachments") or []:
                if a.get("id") == uid:
                    return a
        return None

    def public_cfg(self):
        c = {k: v for k, v in self.cfg.items() if k != "token"}
        access_mode = self.cfg.get("access_mode")
        if access_mode not in _ACCESS_MODES:
            access_mode = "full" if self.cfg.get("default_full") else "read_only"
        c.update(
            meta=self._agent_meta(),
            health=self.health,
            health_busy=self.health_busy,
            agent_inventory=self.agent_registry.inventory(),
            agent_registry_error=self.agent_registry.error,
            version=config.VERSION,
            orchestration_enabled=config.is_orchestration_enabled(self.cfg),
            verify_policy=self.cfg.get("verify_policy", "manual"),
            dispatch_mode=self.cfg.get("dispatch_mode", "all"),
            cli_resume=bool(self.cfg.get("cli_resume", False)),
            access_mode=access_mode,
            presets=self.list_presets(),
        )
        return c

    def update_cfg(self, body):
        with self.state_lock:
            candidate = copy.deepcopy(self.cfg)
            if "user_name" in body:
                candidate["user_name"] = str(body["user_name"])[:40].strip() or "Me"
            if body.get("mode") in ("sequential", "parallel"):
                candidate["mode"] = body["mode"]
            if body.get("dispatch_mode") in _DISPATCH_MODES:
                candidate["dispatch_mode"] = body["dispatch_mode"]
            if "cli_resume" in body:
                candidate["cli_resume"] = bool(body["cli_resume"])
            if body.get("style") in config.STYLES:
                candidate["style"] = body["style"]
            if "timeout_sec" in body:
                candidate["timeout_sec"] = max(30, min(1800, int(body["timeout_sec"])))
            if "memory_on" in body:
                candidate["memory_on"] = bool(body["memory_on"])
            if isinstance(body.get("memory_keywords"), list):
                candidate["memory_keywords"] = [str(k).strip()[:40] for k in body["memory_keywords"] if str(k).strip()][:60]
            if "discuss_rounds" in body:
                candidate["discuss_rounds"] = max(0, min(100, int(body["discuss_rounds"])))
            if body.get("summary_agent") in config.AGENT_IDS:
                candidate["summary_agent"] = body["summary_agent"]
            if body.get("memo_agent") in config.AGENT_IDS + ["off"]:
                candidate["memo_agent"] = body["memo_agent"]
            if "memo_model" in body:
                candidate["memo_model"] = str(body["memo_model"] or "").strip()[:120]
            if body.get("verify_policy") in config.VERIFY_POLICIES:
                candidate["verify_policy"] = body["verify_policy"]
            if "access_mode" in body or "access" in body:
                raw_am = body.get("access_mode") if "access_mode" in body else body.get("access")
                am = str(raw_am or "").strip().lower()
                if am not in _ACCESS_MODES:
                    raise ValueError("access_mode must be 'read_only', 'approve_writes', or 'full'.")
                candidate["access_mode"] = am
                candidate["default_full"] = (am == "full")
            elif "default_full" in body:
                df = bool(body["default_full"])
                candidate["default_full"] = df
                if df:
                    candidate["access_mode"] = "full"
                elif candidate.get("access_mode") == "full":
                    candidate["access_mode"] = "read_only"
            if "default_full_web" in body:
                candidate["default_full_web"] = bool(body["default_full_web"])
            if "orchestration_enabled" in body:
                candidate["orchestration_enabled"] = bool(body["orchestration_enabled"])
            if "domain_checks" in body:
                candidate["domain_checks"] = config.normalize_domain_checks(body["domain_checks"])
            if "startup_preset" in body:
                raw_sp = str(body.get("startup_preset") or "").strip()
                sp = config.clean_startup_preset(raw_sp, candidate.get("presets"))
                if raw_sp and not sp:
                    raise ValueError(f"Unknown preset {raw_sp!r}.")
                candidate["startup_preset"] = sp
            if isinstance(body.get("bins"), dict):
                for a in config.AGENT_IDS:
                    if a in body["bins"]:
                        candidate["bins"][a] = str(body["bins"][a]).strip()[:300]
            config.atomic_write_json(config.CONFIG_PATH, candidate)
            self.cfg = candidate
            if ("default_full" in body or "default_full_web" in body or "access_mode" in body or "access" in body) and not self.busy:
                self._apply_global_full_defaults(self.chat.panel, explicit=False)
                self.chat.panel = self._normalize_panel(self.chat.panel)
                if self.chat.messages:
                    self.chat.save()
            cid = self.chat.id
        self._bump_state("state", {"chat_id": cid})

    # -- v1.8 orchestration / independent verification
    def _build_orchestrator(self, panel: Dict[str, Any], cwd: Path, acp_reviewer=None):
        from aigc.adapters.capabilities import AdapterExecutionBackend
        from aigc.core.experience import Experience
        from aigc.core.orchestrator import Orchestrator
        from aigc.core.router import Router
        from aigc.core.trace import TraceStore

        exp = Experience(config.EXPERIENCE_PATH)
        trace_store = TraceStore(config.TRACES_DIR)

        r_params = inspect.signature(Router.__init__).parameters
        r_kwargs = {}
        if "experience" in r_params:
            r_kwargs["experience"] = exp
        if "cooldowns" in r_params:
            r_kwargs["cooldowns"] = self.cooldowns
        router = Router(**r_kwargs)

        b_params = inspect.signature(AdapterExecutionBackend.__init__).parameters
        avail = {
            "cfg": self.cfg,
            "panel": panel,
            "runner": self.runner,
            "cwd": cwd,
            "timeout_sec": int(self.cfg.get("timeout_sec") or 300),
        }
        b_kwargs = {k: v for k, v in avail.items() if k in b_params}
        backend = AdapterExecutionBackend(**b_kwargs)
        if acp_reviewer:
            backend = self.agent_registry.compose(backend, acp_reviewer, self.runner.cancel)
        # Domain checks are opt-in; with none selected validators stays None so the defaults are unchanged.
        validators = None
        selected = config.normalize_domain_checks(self.cfg.get("domain_checks"))
        if selected:
            from aigc.verification.validators import DEFAULT_CHECKS, domain_checks

            validators = list(DEFAULT_CHECKS) + domain_checks(selected)
        return Orchestrator(
            backend=backend, router=router, experience=exp, trace_store=trace_store, validators=validators
        )

    @staticmethod
    def _format_verification_record(res: Dict[str, Any], worker: str, worker_model: str) -> Dict[str, Any]:
        status = res.get("status") or ""
        det = res.get("deterministic_report") or {}
        verdict = res.get("verdict")
        manifest_sha = res.get("manifest_sha256") or ""
        return {
            "trace_id": res.get("trace_id") or "",
            "status": status,
            "deterministic": det,
            "review": verdict,
            "first_verdict": res.get("first_verdict"),
            "final_verdict": res.get("final_verdict"),
            "manifest_sha256": manifest_sha,
            "worker": res.get("worker") or worker,
            "worker_model": res.get("worker_model") or worker_model,
            "reviewer": res.get("reviewer") or "",
            "reviewer_model": res.get("reviewer_model") or "",
            "calls": int(res.get("calls") or 0),
            "escalation_reasons": list(res.get("escalation_reasons") or []),
            "latency_sec": res.get("latency_sec", 0.0),
            "feedback": None,
            "ts": time.time(),
        }

    def _should_auto_verify(self, msg, history):
        policy = self.cfg.get("verify_policy", "manual")
        if policy == "always":
            return True
        if policy != "auto":
            return False
        from aigc.core.router import assess

        task = next((m.get("text") or "" for m in reversed(history)
                     if m.get("role") == "user" and m.get("kind") == "msg"), "")
        return assess(task, {"draft": msg.get("text") or ""}).needs_review

    def _auto_verify_message(self, chat, msg: Dict[str, Any], history: List[Dict[str, Any]]) -> None:
        seq = msg["seq"]
        worker = msg["role"]
        draft = msg.get("text") or ""
        worker_model = (msg.get("meta") or {}).get("model", "")
        with self.state_lock:
            prev_job = self.job
            panel = copy.deepcopy(chat.panel)
            panel["full"] = False
            enabled = [a for a in panel["order"] if a in config.AGENT_IDS and panel["agents"][a]["enabled"]]
            if worker not in enabled:
                enabled.append(worker)
            distinct_reviewers = [
                a for a in enabled
                if a != worker and self._family(a) != self._family(worker)
            ]
            policy = self.cfg.get("verify_policy", "manual")
            explicit = bool(distinct_reviewers) and policy == "always"
            task = next(
                (x.get("text") or "" for x in reversed(history) if x.get("role") == "user" and x.get("text")),
                "",
            )
            if not task:
                task = chat.goal or draft[:500] or "Verify AI response"
            criteria = chat.steering or chat.goal or ""
            cwd = config.WORK_DIR
            if panel.get("workdir") and any(panel["agents"].get(a, {}).get("mode") == "cli" for a in enabled):
                cand = Path(os.path.expanduser(panel["workdir"]))
                if cand.is_dir():
                    cwd = cand
        self._set_job(f"Verifying {self._agent_meta().get(worker, {}).get('name', worker)}")
        try:
            with self.verify_lock:
                if self.runner.cancel.is_set():
                    return
                orch = self._build_orchestrator(panel, cwd)
                res = orch.run(
                    task=task,
                    enabled=enabled,
                    explicit_verify=explicit,
                    draft=draft,
                    criteria=criteria,
                    preferred_worker=worker,
                    preferred_reviewer=None,
                    context={
                        "chat_id": chat.id,
                        "seq": seq,
                        "explicit_verify": explicit,
                        "verify_policy": policy,
                        "worker_model": worker_model,
                    },
                )
            if self.runner.cancel.is_set():
                return
            verification = self._format_verification_record(res, worker, worker_model)
            with self.state_lock:
                if self.runner.cancel.is_set():
                    return
                cur_msg = chat.find(seq)
                if cur_msg is not None:
                    cur_msg.setdefault("meta", {})["verification"] = verification
                    chat.rev += 1
                    chat.save()
        except Exception:
            pass
        finally:
            self._set_job(prev_job)

    def start_diff_review(
        self,
        builder: str = "",
        repo_dir: str = "",
        task: str = "",
        max_diff_bytes: int = 48_000,
        timeout_sec: float = 120.0,
        force: bool = False,
    ) -> Tuple[bool, Any]:
        """Launch an opt-in cross-vendor read-only diff review job under runner cancellation ownership."""
        from aigc.adapters.review_invoker import default_cli_invoker
        from aigc.verification.diff_review import (
            DEFAULT_MAX_DIFF_BYTES,
            DEFAULT_REVIEW_TIMEOUT_SEC,
            ReviewCache,
            ReviewJob,
            pick_reviewers,
        )
        if self.diff_review_cache is None:
            self.diff_review_cache = ReviewCache()

        with self.state_lock:
            if self.busy:
                return False, {"code": 409, "error": "The AIs are still replying. Wait or press Stop."}
            panel = self.chat.panel
            target_dir = (repo_dir or panel.get("workdir") or "").strip()
            if not target_dir:
                return False, {"code": 400, "error": "Set a repository folder (workdir) before running diff review."}
            b_aid = (builder or "").strip()
            if not b_aid:
                for m in reversed(self.chat.messages):
                    if m.get("role") in config.AGENT_IDS + self._seat_ids() and m.get("kind") in ("msg", "summary"):
                        b_aid = m["role"]
                        break
            if not b_aid:
                b_aid = "gpt"
            available = [a for a in config.AGENT_IDS if resolve_bin(a, self.cfg)]
            reviewers = pick_reviewers(b_aid, available)
            if not reviewers:
                return False, {"code": 409, "error": f"No cross-vendor reviewer CLI is available for builder {b_aid}."}
            self._claim()
            self.job = f"Cross-vendor diff review ({reviewers[0]})"
            chat = self.chat
            cfg_copy = copy.deepcopy(self.cfg)
            panel_copy = copy.deepcopy(panel)
            cap = max(512, min(200_000, int(max_diff_bytes or DEFAULT_MAX_DIFF_BYTES)))
            tsec = max(15.0, min(600.0, float(timeout_sec or DEFAULT_REVIEW_TIMEOUT_SEC)))

        config.WORK_DIR.mkdir(parents=True, exist_ok=True)
        primary_model = (panel_copy.get("agents", {}).get(reviewers[0], {}) or {}).get("model", "")
        fallback_model = (
            (panel_copy.get("agents", {}).get(reviewers[1], {}) or {}).get("model", "")
            if len(reviewers) > 1
            else ""
        )
        base_invoker = default_cli_invoker(cfg_copy, self.runner, config.WORK_DIR, panel=panel_copy)

        def tracked_invoker(reviewer_aid, prompt, t_sec):
            rev_model = (panel_copy.get("agents", {}).get(reviewer_aid, {}) or {}).get("model", "")
            prompt_chars = len(prompt or "")
            t_call = time.monotonic()
            try:
                ok, out, err = base_invoker(reviewer_aid, prompt, t_sec)
            except Exception as exc:
                self._record_usage(
                    reviewer_aid, chat_id=chat.id, model=rev_model, stage="diff_review", kind="diff_review",
                    duration_ms=(time.monotonic() - t_call) * 1000.0,
                    prompt_chars=prompt_chars, response_chars=0, ok=False, error=str(exc),
                )
                raise
            self._record_usage(
                reviewer_aid, chat_id=chat.id, model=rev_model, stage="diff_review", kind="diff_review",
                duration_ms=(time.monotonic() - t_call) * 1000.0,
                prompt_chars=prompt_chars, response_chars=len(out or ""),
                ok=bool(ok), error="" if ok else str(err or ""),
            )
            return ok, out, err

        job = ReviewJob(
            builder_aid=b_aid,
            repo_dir=target_dir,
            available_vendors=available,
            invoker=tracked_invoker,
            task=str(task or ""),
            max_diff_bytes=cap,
            timeout_sec=tsec,
            cancel=self.runner.cancel,
            cache=self.diff_review_cache,
            reviewer_model=primary_model,
            fallback_model=fallback_model,
            force=bool(force),
        )

        def run(target_chat):
            job.run()
            with self.state_lock:
                if job.state == "completed" and job.verdict is not None:
                    v = job.verdict
                    vdict = v.to_dict()
                    tm = job.timings
                    timing_tag = (
                        f"cached · {tm.get('total_ms', 0)}ms"
                        if job.cache_hit
                        else f"capture {tm.get('capture_ms', 0)}ms · review {tm.get('primary_ms', 0) + tm.get('fallback_ms', 0)}ms"
                    )
                    lines = [
                        f"Cross-vendor diff review by **{config.AGENT_META.get(job.used_reviewer, {}).get('name', job.used_reviewer)}** "
                        f"(builder: `{job.builder_aid}` · {timing_tag}): **{v.verdict.upper()}**",
                    ]
                    if job.primary_error:
                        lines.append(f"_Primary reviewer ({job.primary_reviewer}) failed: {job.primary_error}; fell back to {job.used_reviewer}._")
                    if job.snapshot and job.snapshot.truncated:
                        lines.append(f"_Diff truncated to {job.snapshot.included_bytes} / {job.snapshot.total_bytes} bytes._")
                    if v.findings:
                        for f in v.findings:
                            lines.append(f"- **[{f['severity']}]** `{f['location']}` — {f['issue']} (Fix: {f['fix']})")
                    else:
                        lines.append("No findings reported.")
                    target_chat.add(
                        job.used_reviewer,
                        "\n".join(lines),
                        kind="msg",
                        meta={
                            "diff_review": job.to_dict(),
                            "verification": {
                                "status": v.verdict,
                                "reviewer": job.used_reviewer,
                                "manifest_sha256": v.artifact_manifest_sha256,
                                "review": vdict,
                                "deterministic": {"passed": True, "summary": f"git diff snapshot ({job.snapshot.included_bytes if job.snapshot else 0} bytes)"},
                            },
                        },
                    )
                elif job.state == "cancelled":
                    target_chat.add("system", "Cross-vendor diff review cancelled.", kind="system", meta={"diff_review": job.to_dict()})
                else:
                    target_chat.add("system", f"Cross-vendor diff review failed: {job.error}", kind="system", meta={"diff_review": job.to_dict()})

        self._spawn(chat, run)
        return True, {"ok": True, "job_id": job.job_id, "primary_reviewer": reviewers[0], "fallback_reviewer": reviewers[1] if len(reviewers) > 1 else ""}

    def verify_message(self, seq: int, reviewer: Optional[str] = None) -> Tuple[bool, Any]:
        if not config.is_orchestration_enabled(self.cfg):
            return False, {"code": 503, "error": "orchestration disabled"}
        if reviewer is not None:
            reviewer = str(reviewer).strip() or None
        acp_reviewer = reviewer if reviewer in self.agent_registry.reviewer_ids() else None
        if reviewer is not None and reviewer not in config.AGENT_IDS and not acp_reviewer:
            return False, {"code": 400, "error": "Reviewer is not registered or enabled."}

        with self.state_lock:
            if self.busy:
                return False, {"code": 409, "error": "The AIs are still replying. Wait or press Stop."}
            m = self.chat.find(seq)
            if not m:
                return False, {"code": 404, "error": "Message not found."}
            if m.get("role") not in config.AGENT_IDS + self._seat_ids() + self.agent_registry.chat_ids() or m.get("kind") not in ("msg", "summary"):
                return False, {"code": 400, "error": "Only AI replies can be verified."}
            worker = m["role"]
            if config.is_optional_agent(worker) and not self.agent_registry.reviewer_family(worker):
                return False, {"code": 400, "error": "Independent verification is not enabled for this multi-provider route."}
            if reviewer and self._family(reviewer) == self._family(worker):
                return False, {"code": 400, "error": "Independent reviewer must differ from the message author and provider family."}
            self._claim()
            self.job = f"Verifying #{seq}"
            chat = self.chat
            panel = copy.deepcopy(chat.panel)
            panel["full"] = False
            draft = m.get("text") or ""
            history = [x for x in chat.messages if x["seq"] < seq]
            enabled = [a for a in panel["order"] if a in config.AGENT_IDS and panel["agents"][a]["enabled"]]
            enabled = [a for a in enabled if self._family(a) != self._family(worker)]
            if worker not in enabled:
                enabled.append(worker)
            if acp_reviewer:
                # Explicit ACP selection is never allowed to fall back to a paid/native reviewer.
                enabled = [worker, reviewer]
            elif reviewer and reviewer not in enabled:
                enabled.append(reviewer)
            task = next(
                (x.get("text") or "" for x in reversed(history) if x.get("role") == "user" and x.get("text")),
                "",
            )
            if not task:
                task = chat.goal or draft[:500] or "Verify AI response"
            criteria = chat.steering or chat.goal or ""
            cwd = config.WORK_DIR
            if panel.get("workdir") and any(panel["agents"].get(a, {}).get("mode") == "cli" for a in enabled):
                cand = Path(os.path.expanduser(panel["workdir"]))
                if cand.is_dir():
                    cwd = cand
            worker_model = (m.get("meta") or {}).get("model", "")

        try:
            from aigc.core.budget import Blocked

            orch = self._build_orchestrator(panel, config.WORK_DIR, acp_reviewer) if acp_reviewer else self._build_orchestrator(panel, cwd)
            res = orch.run(
                task=task,
                enabled=enabled,
                explicit_verify=True,
                draft=draft,
                criteria=criteria,
                preferred_worker=worker,
                preferred_reviewer=reviewer,
                context={
                    "chat_id": chat.id,
                    "seq": seq,
                    "explicit_verify": True,
                    "verify_policy": self.cfg.get("verify_policy", "manual"),
                    "worker_model": worker_model,
                },
            )
            with self.state_lock:
                if self.runner.cancel.is_set():
                    return False, {"code": 409, "error": "Verification cancelled"}
                verification = self._format_verification_record(res, worker, worker_model)
                status = verification["status"]
                det = verification["deterministic"]
                verdict = verification["review"]
                manifest_sha = verification["manifest_sha256"]
                cur_msg = chat.find(seq)
                if cur_msg is not None:
                    cur_msg.setdefault("meta", {})["verification"] = verification
                    chat.rev += 1
                    chat.save()
        except Blocked as e:
            return False, {"code": 409, "error": str(e)}
        except Exception as e:
            return False, {"code": 500, "error": f"Verification failed: {e}"}
        finally:
            with self.state_lock:
                self._release_job()

        return True, {
            "ok": status != "blocked",
            "trace_id": verification["trace_id"],
            "status": status,
            "deterministic": det,
            "review": verdict,
            "manifest_sha256": manifest_sha,
            "worker": verification["worker"],
            "reviewer": verification["reviewer"],
            "calls": verification["calls"],
            "escalation_reasons": verification["escalation_reasons"],
        }

    def verify_feedback(self, trace_id: str, feedback: str) -> bool:
        from aigc.core.experience import Experience

        tid = str(trace_id or "").strip()
        fb = str(feedback or "").strip().lower()
        if not tid or fb not in ("up", "down"):
            return False
        exp_ok = Experience(config.EXPERIENCE_PATH).record_feedback(tid, fb)
        msg_ok = False
        with self.state_lock:
            for m in self.chat.messages:
                v = (m.get("meta") or {}).get("verification")
                if isinstance(v, dict) and v.get("trace_id") == tid:
                    v["feedback"] = fb
                    self.chat.rev += 1
                    self.chat.save()
                    msg_ok = True
        return bool(exp_ok or msg_ok)

    def experience_summary(self) -> Dict[str, Any]:
        from aigc.core.experience import Experience

        exp = Experience(config.EXPERIENCE_PATH)
        if hasattr(exp, "summary"):
            out = dict(exp.summary())
        else:
            entries = exp.entries() if hasattr(exp, "entries") else []
            out = {"total": len(entries), "entries": entries}
        if "candidates" not in out and hasattr(exp, "score_candidates"):
            scores = exp.score_candidates("", config.AGENT_IDS, role="worker")
            out["candidates"] = {
                aid: {"score": sc.score, "lcb": sc.lcb, "samples": sc.samples, "reason": sc.reason}
                for aid, sc in scores.items()
            }
        return out

    def list_traces(self, limit: int = 50) -> List[Dict[str, Any]]:
        from aigc.core.trace import TraceStore

        lim = max(1, min(200, int(limit or 50)))
        return TraceStore(config.TRACES_DIR).list_recent(limit=lim)

    def get_trace(self, trace_id: str) -> Optional[Dict[str, Any]]:
        from aigc.core.trace import TraceStore

        tid = str(trace_id or "").strip()
        if not re.fullmatch(r"[\w.-]+", tid):
            return None
        return TraceStore(config.TRACES_DIR).get(tid)

    def new_chat(self, setup=None):
        with self.state_lock:
            if self.busy:
                return False
            panel = self.chat.panel
            if setup:
                panel = self._configure_conversation(panel, setup)
            previous = self.chat
            if previous.messages:
                previous.save()
            new = Chat(panel=panel)
            self._copy_panel_extras(new.panel, panel)
            if not setup:
                self._apply_global_full_defaults(new.panel, explicit=False)
            if setup or self.cfg.get("default_full") or self.cfg.get("default_full_web") or self.cfg.get("access_mode") == "approve_writes":
                new.panel = self._normalize_panel(new.panel)
                new.save()
            self.set_current(new)
            if not previous.messages and previous.path.exists():
                previous.path.unlink()
            new_cid = self.chat.id
        self._bump_state("state", {"chat_id": new_cid})
        return True

    def _show_chat(self, c):
        """Make `c` the open thread. Needs state_lock and no running job."""
        if not self.chat.messages and self.chat.path.exists() and self.chat.id != c.id:
            self.chat.path.unlink()
        c.recover_interrupted_retry()
        self.set_current(c)

    def open_chat(self, chat_id):
        with self.state_lock:
            if self.busy:
                return False
            c = Chat.load(chat_id)
            if not c:
                return False
            self._show_chat(c)
            cid = self.chat.id
        self._bump_state("state", {"chat_id": cid})
        return True

    def delete_chats(self, chat_ids, delete_cli_sessions=False):
        """Delete one or more chat threads, uploads, linked traces, and optionally CLI sessions."""
        if not isinstance(chat_ids, (list, tuple)):
            raise ValueError("ids must be a list of chat IDs")
        cleaned = []
        seen = set()
        for raw in chat_ids:
            if not isinstance(raw, str):
                raise ValueError("each chat id must be a string")
            cid = raw.strip()
            if not re.fullmatch(r"[\w-]+", cid):
                raise ValueError(f"Invalid chat_id: {raw!r}")
            if cid not in seen:
                seen.add(cid)
                cleaned.append(cid)
        if not cleaned:
            raise ValueError("ids must not be empty")

        deleted = []
        missing = []
        uploads_removed = 0
        traces_deleted = 0
        agy_ids = []
        seen_agy = set()
        deleted_current = False
        worktrees_to_discard = []

        with self.state_lock:
            if self.busy:
                raise RuntimeError("Can't delete threads while AIs are replying.")
            current_id = self.chat.id
            current_panel = self.chat.panel
            trace_ids = []
            seen_traces = set()
            for cid in cleaned:
                if cid == current_id:
                    deleted_current = True
                    for p_item in (self.chat.patches or []):
                        if isinstance(p_item, dict) and p_item.get("status") in ("pending_approval", "approved"):
                            worktrees_to_discard.append((p_item.get("repo_dir"), p_item.get("worktree_dir"), p_item.get("session_id") or ""))
                    mem_art = extract_chat_artifacts({"messages": self.chat.messages})
                    for ref in mem_art["cli_sessions"]:
                        if ref.get("cli") == "agy" and ref.get("id") not in seen_agy:
                            seen_agy.add(ref["id"])
                            agy_ids.append(ref["id"])
                    for tid in mem_art["trace_ids"]:
                        if tid not in seen_traces:
                            seen_traces.add(tid)
                            trace_ids.append(tid)
                else:
                    loaded = Chat.load(cid)
                    if loaded is not None:
                        for p_item in (loaded.patches or []):
                            if isinstance(p_item, dict) and p_item.get("status") in ("pending_approval", "approved"):
                                worktrees_to_discard.append((p_item.get("repo_dir"), p_item.get("worktree_dir"), p_item.get("session_id") or ""))
                res = delete_chat(cid)
                if res["deleted"] or cid == current_id:
                    deleted.append(cid)
                else:
                    missing.append(cid)
                if res["uploads_removed"]:
                    uploads_removed += 1
                for ref in res["cli_sessions"]:
                    if ref.get("cli") == "agy" and ref.get("id") not in seen_agy:
                        seen_agy.add(ref["id"])
                        agy_ids.append(ref["id"])
                for tid in res["trace_ids"]:
                    if tid not in seen_traces:
                        seen_traces.add(tid)
                        trace_ids.append(tid)

            traces_dir = getattr(config, "TRACES_DIR", config.APP_DIR / "traces")
            for tid in trace_ids:
                if re.fullmatch(r"[A-Za-z0-9_.\-]{1,80}", tid) and ".." not in tid:
                    tp = traces_dir / f"{tid}.json"
                    try:
                        if tp.exists():
                            tp.unlink(missing_ok=True)
                            traces_deleted += 1
                    except OSError:
                        pass

            if deleted_current:
                next_chat = None
                for item in list_chats():
                    candidate = Chat.load(item["id"])
                    if candidate:
                        next_chat = candidate
                        break
                if next_chat is None:
                    next_chat = Chat(panel=current_panel)
                    self._copy_panel_extras(next_chat.panel, current_panel)
                else:
                    next_chat.recover_interrupted_retry()
                self.set_current(next_chat)
            new_current = self.chat.id
            agy_bin = resolve_bin("gemini", self.cfg) if delete_cli_sessions and agy_ids else None

        for r_dir, w_dir, s_id in worktrees_to_discard:
            if w_dir:
                try:
                    self.worktrees.discard_worktree(r_dir, w_dir, session_id=s_id)
                except Exception:
                    pass

        agy_res = {"attempted": 0, "deleted": 0, "ok": True, "error": "", "ids": []}
        if delete_cli_sessions and agy_ids:
            from aigc.adapters.gemini import delete_agy_conversations
            agy_res = delete_agy_conversations(agy_ids, binp=agy_bin)

        self._bump_state("state", {"chat_id": new_current})
        return {
            "ok": True,
            "deleted": deleted,
            "missing": missing,
            "uploads_removed": uploads_removed,
            "traces_deleted": traces_deleted,
            "current": new_current,
            "switched": deleted_current,
            "cli_cleanup": {
                "requested": bool(delete_cli_sessions),
                "agy": agy_res,
                "ephemeral_clis": ["codex", "claude", "pi"],
            },
        }

    # -- reusable team presets
    def _preset_availability(self, preset):
        inv_found = {
            entry.get("id"): bool(entry.get("found"))
            for entry in self.agent_registry.inventory()
            if isinstance(entry, dict) and entry.get("id")
        }
        chat_ids = set(self.agent_registry.chat_ids())
        avail, unavail = [], []
        p_seats = preset.get("seats") if isinstance(preset.get("seats"), dict) else {}
        c_seats = self.cfg.get("seats") if isinstance(self.cfg.get("seats"), dict) else {}
        for aid in preset.get("participants") or []:
            base = config.base_cli(aid) or (p_seats.get(aid) or {}).get("base") or (c_seats.get(aid) or {}).get("base")
            if base:
                ok = bool(resolve_bin(base, self.cfg))
            else:
                ok = aid in chat_ids and inv_found.get(aid, False)
            if ok:
                avail.append(aid)
            else:
                unavail.append(aid)
        return avail, unavail

    def _decorate_preset(self, preset, builtin=False):
        avail, unavail = self._preset_availability(preset)
        item = copy.deepcopy(preset)
        item["builtin"] = bool(builtin)
        item["available"] = avail
        item["unavailable"] = unavail
        item["ready"] = len(avail) > 0
        return item

    def list_presets(self):
        out = []
        for pid, preset in config.BUILTIN_PRESETS.items():
            out.append(self._decorate_preset(preset, builtin=True))
        custom = config.clean_presets(self.cfg.get("presets"))
        for pid, preset in custom.items():
            out.append(self._decorate_preset(preset, builtin=False))
        return out

    def save_preset(self, body):
        if not isinstance(body, dict):
            raise ValueError("Preset payload must be an object.")
        name = str(body.get("name") or "").strip()[:60]
        if not name:
            raise ValueError("Preset name is required.")
        explicit_id = str(body.get("id") or "").strip().lower()
        if explicit_id:
            if explicit_id in config.BUILTIN_PRESETS:
                raise ValueError(f"Cannot overwrite built-in preset {explicit_id!r}.")
            if not config.is_valid_preset_id(explicit_id):
                raise ValueError("Invalid preset id (use lowercase letters, numbers, '-' or '_').")

        with self.state_lock:
            presets = config.clean_presets(self.cfg.get("presets"))
            if explicit_id:
                raw_id = explicit_id
            else:
                slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:54]
                base_id = slug if len(slug) >= 2 else f"preset-{uuid.uuid4().hex[:6]}"
                raw_id = base_id
                n = 2
                while raw_id in config.BUILTIN_PRESETS or raw_id in presets:
                    raw_id = f"{base_id[:50]}-{n}"
                    n += 1
            if raw_id not in presets and len(presets) >= 40:
                raise ValueError("Maximum of 40 custom presets reached.")
            if body.get("from_current"):
                p = self._normalize_panel(self.chat.panel)
                participants = [a for a in p["order"] if p["agents"].get(a, {}).get("enabled")]
                if not participants:
                    raise ValueError("No active agents in the current thread to save.")
                mode = "team" if p.get("conversation_mode") == "team" else "direct"
                leader = p.get("leader") if p.get("leader") in participants else ""
                team = copy.deepcopy(p.get("team") or {}) if mode == "team" else {}
                agents = {}
                seats = {}
                cur_seats = config.clean_seats(self.cfg.get("seats"))
                for aid in participants:
                    st = p["agents"].get(aid) or {}
                    agents[aid] = {
                        "model": str(st.get("model") or "").strip()[:120],
                        "effort": str(st.get("effort") or "").strip()[:32],
                        "mode": "cli" if st.get("mode") == "cli" else "normal",
                        "web": bool(st.get("web", False)),
                    }
                    if aid in cur_seats:
                        seats[aid] = copy.deepcopy(cur_seats[aid])
                raw_entry = {
                    "id": raw_id,
                    "name": name,
                    "description": str(body.get("description") or "").strip()[:240],
                    "conversation_mode": mode,
                    "leader": leader,
                    "participants": participants,
                    "team": team,
                    "agents": agents,
                    "seats": seats,
                }
            else:
                raw_entry = dict(body, id=raw_id, name=name)

            cleaned = config.clean_presets({raw_id: raw_entry})
            if raw_id not in cleaned:
                raise ValueError("Preset must include at least one valid participant.")
            presets[raw_id] = cleaned[raw_id]
            self.cfg["presets"] = presets
            self.save_cfg()
            saved = presets[raw_id]
        return self._decorate_preset(saved, builtin=False)

    def delete_preset(self, preset_id):
        pid = str(preset_id or "").strip()
        if not pid:
            raise ValueError("Preset id is required.")
        if pid in config.BUILTIN_PRESETS:
            raise ValueError("Built-in presets cannot be deleted.")
        with self.state_lock:
            presets = config.clean_presets(self.cfg.get("presets"))
            if pid not in presets:
                raise ValueError(f"Unknown preset {pid!r}.")
            del presets[pid]
            self.cfg["presets"] = presets
            self.save_cfg()
        return {"ok": True, "deleted": pid}

    def deploy_preset(self, preset_id, new_chat=True, goal=""):
        pid = str(preset_id or "").strip()
        with self.state_lock:
            if self.busy:
                raise RuntimeError("Stop the current turn before deploying a preset.")
            preset = config.BUILTIN_PRESETS.get(pid) or config.clean_presets(self.cfg.get("presets")).get(pid)
            if not preset:
                raise ValueError(f"Unknown preset {pid!r}.")
            avail, unavail = self._preset_availability(preset)
            if not avail:
                raise RuntimeError("None of this preset's agents are available on this device.")

            preset_seats = config.clean_seats(preset.get("seats"))
            seats = config.clean_seats(self.cfg.get("seats"))
            seats_changed = False
            for sid, sval in preset_seats.items():
                if sid in avail and sid not in seats:
                    seats[sid] = sval
                    seats_changed = True
            if seats_changed:
                self.cfg["seats"] = seats
                self.save_cfg()

            handoff = preset.get("handoff") if isinstance(preset.get("handoff"), dict) else {}
            auto_handoff = (
                str(handoff.get("mode") or "").strip().lower() == "lead_worker"
                and bool(handoff.get("auto_handoff"))
            )
            handoff_lead = str(handoff.get("lead") or "").strip() if auto_handoff else ""

            mode = "team" if preset.get("conversation_mode") == "team" else "direct"
            if auto_handoff and handoff_lead in avail:
                leader = handoff_lead
            else:
                leader = preset.get("leader") if preset.get("leader") in avail else (avail[0] if mode == "team" else "")
            team_cfg = {}
            if mode == "team":
                t_in = preset.get("team") or {}
                orch = t_in.get("orchestrator") if t_in.get("orchestrator") in avail else (leader or avail[0])
                coord = t_in.get("coordinator") if t_in.get("coordinator") in avail else orch
                ex = [a for a in (t_in.get("executors") or []) if a in avail]
                if not ex:
                    ex = [a for a in avail if a != orch] or [orch]
                vfy = t_in.get("verifier") if t_in.get("verifier") in avail else ""
                if vfy:
                    vf = self._team_family(vfy)
                    used_fams = {self._team_family(a) for a in [orch, coord, *ex]}
                    if not vf or vf in used_fams or any(not self._team_family(a) for a in [orch, coord, *ex]):
                        vfy = ""
                team_cfg = {
                    "orchestrator": orch,
                    "coordinator": coord,
                    "executors": ex,
                    "verifier": vfy,
                    "policy": t_in.get("policy") or "adaptive",
                }
                leader = leader or orch

            base_panel = config.DEFAULT_PANEL if new_chat else self.chat.panel
            setup_body = {
                "conversation_mode": mode,
                "participants": avail,
                "leader": leader,
                "team": team_cfg,
            }
            if auto_handoff:
                setup_body["dispatch_mode"] = "leader"
            elif preset.get("dispatch_mode") in _DISPATCH_MODES:
                setup_body["dispatch_mode"] = preset["dispatch_mode"]
            preset_access = str(preset.get("access_mode") or "").strip().lower()
            if preset_access in _ACCESS_MODES:
                setup_body["access_mode"] = preset_access
            candidate = self._configure_conversation(base_panel, setup_body)
            if preset.get("speak_order") == "participants":
                candidate["order"] = list(avail) + [a for a in candidate["order"] if a not in avail]
                candidate["speak_order"] = "participants"
            else:
                candidate.pop("speak_order", None)
            save_final = final_output.clean_save_final(preset.get("save_final"))
            if save_final:
                candidate["save_final"] = save_final
            else:
                candidate.pop("save_final", None)
            repeat_until = final_output.clean_repeat_until(preset.get("repeat_until"))
            if repeat_until:
                candidate["repeat_until"] = repeat_until
            else:
                candidate.pop("repeat_until", None)

            if self.models and not self.cfg.get("model_catalog"):
                resolved_models = config.resolve_recipe_models(preset, self.cfg, catalog=self.models)
            else:
                resolved_models = config.resolve_recipe_models(preset, self.cfg)
            ov_map = preset.get("agents") or {}
            tiers_map = preset.get("model_tiers") if isinstance(preset.get("model_tiers"), dict) else {}
            for aid in avail:
                if aid not in candidate["agents"]:
                    continue
                ov = ov_map.get(aid) if isinstance(ov_map.get(aid), dict) else {}
                if "model" in ov:
                    candidate["agents"][aid]["model"] = str(ov["model"] or "")[:120]
                if "effort" in ov:
                    candidate["agents"][aid]["effort"] = str(ov["effort"] or "")[:32]
                if ov.get("mode") in ("normal", "cli"):
                    candidate["agents"][aid]["mode"] = ov["mode"]
                if "web" in ov:
                    candidate["agents"][aid]["web"] = bool(ov["web"])
                if resolved_models.get(aid):
                    candidate["agents"][aid]["model"] = str(resolved_models[aid])[:120]
                if not candidate["agents"][aid].get("effort"):
                    tier_name = str(tiers_map.get(aid) or ov.get("tier") or "").strip().lower()
                    if tier_name:
                        vendor = config.base_cli(aid) or (seats.get(aid) or {}).get("base") or ""
                        tier_eff = config.resolve_tier_effort(vendor, tier_name)
                        if tier_eff:
                            candidate["agents"][aid]["effort"] = tier_eff
            self._apply_global_full_defaults(candidate, explicit=False)
            candidate = self._normalize_panel(candidate)

            if new_chat:
                previous = self.chat
                if previous.messages:
                    previous.save()
                c = Chat(panel=candidate)
                self._copy_panel_extras(c.panel, candidate)
                if goal:
                    c.goal = config.clean_brief(goal)
                c.panel = self._normalize_panel(c.panel)
                c.save()
                self.set_current(c)
                if not previous.messages and previous.path.exists() and previous.id != c.id:
                    previous.path.unlink()
            else:
                self.chat.panel = candidate
                if goal:
                    self.chat.goal = config.clean_brief(goal)
                self.chat.save()

            res = {
                "ok": True,
                "preset": pid,
                "name": preset["name"],
                "chat_id": self.chat.id,
                "new_chat": bool(new_chat),
                "participants": avail,
                "skipped": unavail,
                "leader": candidate.get("leader", ""),
                "dispatch_mode": candidate.get("dispatch_mode", self._effective_dispatch_mode(self.chat)),
                "conversation_mode": candidate.get("conversation_mode", "direct"),
                "resolved_models": resolved_models,
            }
            cid = self.chat.id
        self._bump_state("state", {"chat_id": cid, "preset": pid})
        return res

    apply_preset = deploy_preset

    def apply_startup_preset(self):
        """Deploy cfg['startup_preset'] into a fresh thread; called once when the server starts.

        Returns the deploy result, or None when no startup preset is set or it cannot be deployed
        (the last thread is then reopened as before, and the reason is printed).
        """
        pid = config.clean_startup_preset(self.cfg.get("startup_preset"), self.cfg.get("presets"))
        if not pid:
            return None
        try:
            return self.deploy_preset(pid, new_chat=True)
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[warn] startup preset {pid!r} not applied: {exc}", file=sys.stderr)
            return None

    def export_md(self, chat_id):
        c = Chat.load(chat_id) if chat_id and chat_id != self.chat.id else self.chat
        if not c:
            return None, None
        user = self.cfg["user_name"]
        lines = [f"# {c.title or 'AI group chat'}", "", f"_Exported {time.strftime('%Y-%m-%d %H:%M')}_", ""]
        for m in c.messages:
            if m["kind"] in ("system", "files"):
                continue
            who = user if m["role"] == "user" else self._agent_meta().get(m["role"], {}).get(
                "name", (m.get("meta") or {}).get("agent_name") or m["role"])
            if (m.get("meta") or {}).get("via"):
                who += f" via {m['meta']['via']} to {', '.join(m['meta'].get('to_names') or [])}"
            tag = " · ".join(str(m.get("meta", {}).get(k)) for k in ("model", "effort") if m.get("meta", {}).get(k))
            if m.get("meta", {}).get("mode") == "cli":
                tag = ("CLI · " + tag) if tag else "CLI"
            who_md = f"{who} ({tag})" if tag else who
            if m["kind"] == "pass":
                lines += [f"_{who} passed._", ""]
            elif m["kind"] == "error":
                lines += [f"**{who_md}** (error): {m['text']}", ""]
            elif m["kind"] == "summary":
                lines += [f"**{who_md}, summary:**", "", m["text"], ""]
            elif m["kind"] == "compare":
                meta = m.get("meta") or {}
                vote = meta.get("vote")
                lines += [f"**{who}, blind test:**", ""]
                for i, v in enumerate(meta.get("variants") or []):
                    mark = " (picked)" if vote == i else ""
                    lines += [f"_{setting_label(v)}{mark}:_", "", v.get("text") or "", ""]
                if vote == "tie":
                    lines += ["_Picked: tie._", ""]
            else:
                lines += [f"**{who_md}:**", "", m["text"], ""]
        return f"{c.id}.md", "\n".join(lines)
