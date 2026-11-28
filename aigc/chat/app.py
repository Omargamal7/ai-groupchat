"""Group chat application state, turn orchestration, retries, blind tests, and memos."""

import copy
import json
import os
import random
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path

from aigc import config
from aigc.adapters import catalog
from aigc.adapters.runner import QuietDraft, Runner, quick_run, resolve_bin, tail, write_support_files
from aigc.chat.prompts import _hist_block, build_prompt, is_pass, memo_backlog, memo_prompt, parse_targets
from aigc.execution.workspaces import diff_snapshots, files_note, snapshot_dir
from aigc.intelligence.memory.shared import MEM_STATE
from aigc.storage.blindtests import setting_label
from aigc.storage.chats import Chat
from aigc.storage.uploads import chat_upload_dir, extract_pdf_text, sniff


class Draft:
    """Live text/status of one AI's reply while it streams (read by the UI through /api/state)."""

    def __init__(self, app, aid):
        self.app, self.aid, self.text = app, aid, ""

    def _set(self, **kw):
        with self.app.state_lock:
            d = self.app.drafts.get(self.aid)
            if d is not None:
                d.update(kw)

    def append(self, t):
        self.text += t
        self._set(text=self.text, status="")

    def replace(self, t):
        self.text = t
        self._set(text=t, status="")

    def status(self, s):
        self._set(status=s)


class App:
    def __init__(self):
        for d in (config.APP_DIR, config.CHATS_DIR, config.WORK_DIR, config.TMP_DIR, config.UPLOADS_DIR):
            d.mkdir(parents=True, exist_ok=True)
        write_support_files()
        self.cfg = config.load_config()
        self.runner = Runner()
        self.bg_runner = Runner()   # background jobs (thread summaries); Stop doesn't touch them
        self.state_lock = threading.Lock()
        self.stats_lock = threading.Lock()
        self.busy = False
        self.job = ""               # what a multi-step job is doing ("Round 2 of 5", "Summing up · Claude")
        self.memo_busy = False
        self.typing = []
        self.drafts = {}            # aid -> {"text", "status", "since"} while a reply streams
        self.pending_uploads = {}   # upload id -> attachment meta, until it is sent with a message
        self.health = {}
        self.health_busy = False
        self.models = {}
        self.models_busy = False
        self.chat = Chat.load(self.cfg.get("current_chat") or "") or Chat()
        self.set_current(self.chat)

    def set_current(self, chat):
        self.chat = chat
        self.cfg["current_chat"] = chat.id
        config.atomic_write_json(config.CONFIG_PATH, self.cfg)

    def save_cfg(self):
        config.atomic_write_json(config.CONFIG_PATH, self.cfg)

    # -- conversation turns and jobs (one at a time; `busy` guards them)
    def _set_job(self, text):
        with self.state_lock:
            self.job = text

    def _note(self, chat, text):
        with self.state_lock:
            chat.add("system", text, kind="system")

    def _claim(self):
        """Take the busy flag. Call with state_lock held and after checking `busy`."""
        self.busy = True
        self.job = ""
        self.runner.cancel.clear()

    def _spawn(self, chat, fn, *args):
        """Run a turn or job in the background and always release the busy flag afterwards."""
        def run():
            try:
                fn(chat, *args)
            except Exception as e:      # keep the app usable whatever went wrong
                with self.state_lock:
                    chat.add("system", f"Something went wrong: {e}", kind="system")
            finally:
                with self.state_lock:
                    if self.runner.cancel.is_set():
                        chat.add("system", "Stopped.", kind="system")
                    self.typing = []
                    self.drafts = {}
                    self.busy = False
                    self.job = ""
                self.update_memo_later(chat)

        threading.Thread(target=run, daemon=True).start()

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
        msg = self.chat.add("user", text.strip() or "(attachments)", meta=meta, save=False)
        if atts:
            msg["attachments"] = [{k: a[k] for k in ("id", "name", "kind", "mime", "size", "file")} for a in atts]
            for a in atts:
                self.pending_uploads.pop(a["id"], None)
        self.chat.save()
        return msg

    def start_turn(self, text, kind, attachment_ids=None, kids="auto", rounds=1):
        with self.state_lock:
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            panel = self.chat.panel
            enabled = [a for a in panel["order"] if panel["agents"][a]["enabled"]]
            if not enabled:
                return False, "Turn on at least one AI in this thread's lineup."
            mentioned = parse_targets(text) if kind == "reply" else []
            if mentioned:
                responders = [a for a in panel["order"] if a in mentioned and panel["agents"][a]["enabled"]]
                if not responders:
                    return False, "The AI you mentioned is switched off in this thread."
            else:
                responders = enabled
            if kind == "discuss" and not any(m["role"] in config.AGENT_IDS and m["kind"] in config.HISTORY_KINDS
                                             for m in self.chat.messages):
                return False, "Nothing to discuss yet. Send a message first."
            atts = self._take_attachments(attachment_ids)
            if atts is None:
                return False, "An attachment is missing or belongs to another thread. Attach it again."
            if kind == "reply" and not text.strip() and not atts:
                return False, "Empty message."
            self._claim()
            MEM_STATE["kids"] = kids if kids in ("auto", "on", "off") else "auto"
            if kind == "reply":
                self._add_user(text, atts)
            chat = self.chat
        self._spawn(chat, self._turn, responders, kind, max(0, int(rounds or 0)) if kind == "discuss" else 1)
        return True, ""

    def _run_agent(self, chat, aid, history, kind, over=None):
        """Run one AI on `history`, streaming into its draft. `over` overrides its thread settings
        (model, effort, mode, web, full). Returns (result, meta, partial text)."""
        with self.state_lock:
            if aid not in self.typing:
                self.typing.append(aid)
            self.drafts[aid] = {"text": "", "status": "starting", "since": time.time()}
            panel = copy.deepcopy(chat.panel)
            memo = dict(chat.memo or {})
            goal, steering = chat.goal, chat.steering
        over = dict(over or {})
        if "full" in over:
            panel["full"] = bool(over.pop("full"))
        panel["agents"][aid].update({k: v for k, v in over.items() if k in panel["agents"][aid]})
        cfg = self.cfg
        binp = resolve_bin(aid, cfg)
        t0 = time.time()
        sel = dict(panel["agents"][aid], full=bool(panel.get("full")))
        cwd = config.WORK_DIR
        folder_err = ""
        if (sel["mode"] == "cli" or sel["full"]) and panel.get("workdir"):
            cwd = Path(os.path.expanduser(panel["workdir"]))
            if not cwd.is_dir():
                folder_err = f"Folder for CLI mode not found: {cwd}"
        if not binp:
            res = {
                "ok": False,
                "error": f"`{config.AGENT_META[aid]['cli']}` not found on PATH. Install it or set its path in Settings.",
                "meta": {},
            }
        elif folder_err:
            res = {"ok": False, "error": folder_err, "meta": {}}
        else:
            rules, convo, att = build_prompt(aid, cfg, panel, history, kind, cwd, chat.id, memo, goal, steering)
            before = snapshot_dir(cwd) if sel["full"] else None
            res = catalog.RUNNERS[aid](
                self.runner, binp, sel, cwd, rules, convo, int(cfg.get("timeout_sec") or 300),
                Draft(self, aid), att,
            )
            if before is not None:
                try:
                    res = dict(res, changed=(diff_snapshots(before, snapshot_dir(cwd)), str(cwd)))
                except Exception:       # the note is a convenience; never fail the turn over it
                    pass
        secs = round(time.time() - t0, 1)
        with self.state_lock:
            if aid in self.typing:
                self.typing.remove(aid)
            partial = (self.drafts.pop(aid, None) or {}).get("text", "").strip()
        meta = dict(res.get("meta") or {}, secs=secs, mode=sel["mode"])
        if not res.get("ok") and res.get("timed_out"):
            res = dict(res, error=f"Timed out after {cfg.get('timeout_sec')} s.\n{res.get('error') or ''}".strip())
        return res, meta, partial

    def _files_note(self, chat, aid, res, outcome):
        """After a Full access turn: list what changed in the working folder. Needs state_lock."""
        if not res.get("changed"):
            return
        diff, root = res["changed"]
        text = files_note(diff, root, config.AGENT_META[aid]["name"], outcome)
        if text:
            chat.add("system", text, kind="files", meta={"after": aid})

    def _one(self, chat, aid, history, kind):
        """One AI's turn in a round. Returns 'ok', 'pass', 'error' or 'stopped'."""
        res, meta, partial = self._run_agent(chat, aid, history, kind)
        meta["turn"] = kind
        with self.state_lock:
            if self.runner.cancel.is_set() and not res.get("ok"):
                if partial:      # Stop pressed mid-reply: keep what had streamed so far
                    chat.add(aid, partial, meta=dict(meta, stopped=True))
                outcome = "stopped"
            elif res.get("ok"):
                if is_pass(res["text"]):
                    chat.add(aid, "", kind="pass", meta=meta)
                    outcome = "pass"
                else:
                    chat.add(aid, res["text"], meta=meta)
                    outcome = "ok"
            else:
                chat.add(aid, res.get("error") or "Unknown error", kind="error", meta=meta)
                outcome = "error"
            self._files_note(chat, aid, res, outcome)
            return outcome

    def _round_once(self, chat, responders, kind):
        if self.cfg.get("mode") == "parallel":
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
        for a in responders:
            if self.runner.cancel.is_set():
                break
            outs.append(self._one(chat, a, list(chat.messages), kind))
        return outs

    def _turn(self, chat, responders, kind, rounds):
        """A reply round, or `rounds` rounds of discussion (0 = until Stop or until nobody has anything new)."""
        if kind != "discuss":
            self._round_once(chat, responders, kind)
            return
        n = 0
        while not self.runner.cancel.is_set() and (rounds == 0 or n < rounds):
            n += 1
            self._set_job(f"Round {n} of {rounds}" if rounds else f"Round {n} · until you press Stop")
            outs = self._round_once(chat, responders, "discuss")
            if self.runner.cancel.is_set():
                break
            if not any(o == "ok" for o in outs):
                if outs and all(o == "pass" for o in outs):
                    why = "everyone passed"
                elif outs and all(o == "error" for o in outs):
                    why = "every AI hit an error"
                else:
                    why = "nobody had anything new"
                self._note(chat, f"Discussion ended after round {n}: {why}.")
                break

    # Sum up
    def start_summary(self, aid):
        if aid not in config.AGENT_IDS:
            return False, "Pick GPT, Gemini or Claude."
        with self.state_lock:
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            if not any(m["role"] in config.AGENT_IDS and m["kind"] in ("msg", "compare") for m in self.chat.messages):
                return False, "Nothing to sum up yet."
            self._claim()
            self.cfg["summary_agent"] = aid
            self.save_cfg()
            chat = self.chat
        self._spawn(chat, self._summary, aid)
        return True, ""

    def _summary(self, chat, aid):
        self._set_job(f"Summing up · {config.AGENT_META[aid]['name']}")
        res, meta, partial = self._run_agent(chat, aid, list(chat.messages), "summary", config.SUMMARY_SETTINGS)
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

    # Retry one AI's message, optionally with another model / effort
    def start_retry(self, seq, model=None, effort=None):
        with self.state_lock:
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            m = self.chat.find(seq)
            if not m or m.get("role") not in config.AGENT_IDS or m.get("kind") not in ("msg", "error", "pass", "summary"):
                return False, "That message can't be retried."
            self._claim()
            m.setdefault("meta", {})["retrying"] = True
            self.chat.rev += 1
            self.chat.save()
            chat = self.chat
        over = {}
        if model is not None:
            over["model"] = str(model).strip()[:120]
        if effort is not None:
            over["effort"] = str(effort).strip()[:20]
        self._spawn(chat, self._retry, seq, over)
        return True, ""

    def _retry(self, chat, seq, over):
        m = chat.find(seq)
        aid = m["role"]
        kind = (m.get("meta") or {}).get("turn") or ("summary" if m["kind"] == "summary" else "reply")
        if kind == "summary":
            over = dict(over, **config.SUMMARY_SETTINGS)
        history = [x for x in chat.messages if x["seq"] < seq]
        self._set_job(f"Retrying {config.AGENT_META[aid]['name']}")
        try:
            res, meta, _partial = self._run_agent(chat, aid, history, kind, over)
        except Exception:
            with self.state_lock:
                m.setdefault("meta", {}).pop("retrying", None)
                chat.rev += 1
                chat.save()
            raise
        meta["turn"] = kind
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
            else:
                m["text"], m["kind"] = res.get("error") or "Unknown error", "error"
            m["meta"] = dict(meta, retry=len(versions))
            m["ts"] = time.time()
            chat.rev += 1
            chat.save()
            self._files_note(chat, aid, res, "ok" if res.get("ok") else "error")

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
            if self.busy:
                return False, "The AIs are still replying. Wait or press Stop."
            atts = self._take_attachments(attachment_ids)
            if atts is None:
                return False, "An attachment is missing or belongs to another thread. Attach it again."
            if not text.strip() and not atts:
                return False, "Write the question to test in the message box first."
            self._claim()
            MEM_STATE["kids"] = kids if kids in ("auto", "on", "off") else "auto"
            self._add_user(text, atts, meta={"blind_test": aid})
            chat = self.chat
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
            # read-only on purpose: running the same request twice with Full access could do things twice
            res, meta, partial = self._run_agent(chat, aid, history, "reply", dict(v, full=False))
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
            record = {"ts": time.time(), "chat": self.chat.id, "seq": seq, "aid": m["role"], "winner": meta["vote"],
                      "variants": [{k: v.get(k) for k in ("model", "effort", "used_model", "secs", "ok")}
                                   for v in meta.get("variants") or []]}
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
        aid = self.cfg.get("memo_agent") or "off"
        if aid not in config.AGENT_IDS or self.memo_busy:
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
            rules, convo = memo_prompt(user, old, "\n\n".join(b for _, b in take))
            sel = dict(panel["agents"][aid], mode="normal", web=False, full=False, effort="low")
            timeout = int(self.cfg.get("timeout_sec") or 300)
            nothing = {"images": [], "dirs": []}
            r = catalog.RUNNERS[aid](self.bg_runner, binp, sel, config.WORK_DIR, rules, convo, timeout, QuietDraft(), nothing)
            if not r.get("ok"):                # this model may not take "low": try its default effort
                sel["effort"] = ""
                r = catalog.RUNNERS[aid](self.bg_runner, binp, sel, config.WORK_DIR, rules, convo, timeout, QuietDraft(), nothing)
            text = (r.get("text") or "").strip() if r.get("ok") else ""
            if not text or is_pass(text):
                return
            with self.state_lock:
                # save into whichever object holds this thread now (it may have been reopened meanwhile)
                dst = self.chat if self.chat.id == chat_id else Chat.load(chat_id)
                if dst:
                    dst.memo = {"upto": take[-1][0], "text": text[:8000], "by": aid, "ts": time.time()}
                    dst.save()
        finally:
            self.memo_busy = False

    def stop(self):
        if self.busy:
            self.runner.stop_all()

    # -- per-thread lineup
    def update_panel(self, body):
        with self.state_lock:
            p = copy.deepcopy(self.chat.panel)
            if isinstance(body.get("order"), list) and sorted(body["order"]) == sorted(config.AGENT_IDS):
                p["order"] = body["order"]
            for a in config.AGENT_IDS:
                src = (body.get("agents") or {}).get(a)
                if isinstance(src, dict):
                    for k in ("enabled", "model", "effort", "mode", "web"):
                        if k in src:
                            p["agents"][a][k] = src[k]
            if "workdir" in body:
                p["workdir"] = body["workdir"]
            if "full" in body:
                p["full"] = bool(body["full"])
            self.chat.panel = config.clean_panel(p)
            self.chat.save()
            return self.chat.panel

    def update_brief(self, body):
        """Set this thread's Goal and/or Steering (empty string clears)."""
        with self.state_lock:
            if "goal" in body:
                self.chat.goal = config.clean_brief(body["goal"])
            if "steering" in body:
                self.chat.steering = config.clean_brief(body["steering"])
            self.chat.save()
            return {"goal": self.chat.goal, "steering": self.chat.steering}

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
            return {"chat_id": c.id, "title": c.title, "seq": c.seq, "rev": c.rev, "messages": msgs,
                    "busy": self.busy, "job": self.job, "typing": list(self.typing), "panel": c.panel,
                    "memo": bool((c.memo or {}).get("text")), "goal": c.goal, "steering": c.steering,
                    "drafts": {a: {"text": d["text"], "status": d["status"], "secs": round(time.time() - d["since"])}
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
        c.update(meta=config.AGENT_META, health=self.health, health_busy=self.health_busy, version=config.VERSION)
        return c

    def update_cfg(self, body):
        with self.state_lock:
            if "user_name" in body:
                self.cfg["user_name"] = str(body["user_name"])[:40].strip() or "Me"
            if body.get("mode") in ("sequential", "parallel"):
                self.cfg["mode"] = body["mode"]
            if body.get("style") in config.STYLES:
                self.cfg["style"] = body["style"]
            if "timeout_sec" in body:
                self.cfg["timeout_sec"] = max(30, min(1800, int(body["timeout_sec"])))
            if "memory_on" in body:
                self.cfg["memory_on"] = bool(body["memory_on"])
            if isinstance(body.get("memory_keywords"), list):
                self.cfg["memory_keywords"] = [str(k).strip()[:40] for k in body["memory_keywords"] if str(k).strip()][:60]
            if "discuss_rounds" in body:
                self.cfg["discuss_rounds"] = max(0, min(100, int(body["discuss_rounds"])))
            if body.get("summary_agent") in config.AGENT_IDS:
                self.cfg["summary_agent"] = body["summary_agent"]
            if body.get("memo_agent") in config.AGENT_IDS + ["off"]:
                self.cfg["memo_agent"] = body["memo_agent"]
            if isinstance(body.get("bins"), dict):
                for a in config.AGENT_IDS:
                    if a in body["bins"]:
                        self.cfg["bins"][a] = str(body["bins"][a]).strip()[:300]
            self.save_cfg()

    def new_chat(self):
        with self.state_lock:
            if self.busy:
                return False
            if self.chat.messages:
                self.chat.save()
            elif self.chat.path.exists():
                self.chat.path.unlink()     # don't keep empty threads around
            self.set_current(Chat(panel=self.chat.panel))   # new thread starts with the current lineup
            return True

    def open_chat(self, chat_id):
        with self.state_lock:
            if self.busy:
                return False
            c = Chat.load(chat_id)
            if not c:
                return False
            if not self.chat.messages and self.chat.path.exists() and self.chat.id != c.id:
                self.chat.path.unlink()
            self.set_current(c)
            return True

    def export_md(self, chat_id):
        c = Chat.load(chat_id) if chat_id and chat_id != self.chat.id else self.chat
        if not c:
            return None, None
        user = self.cfg["user_name"]
        lines = [f"# {c.title or 'AI group chat'}", "", f"_Exported {time.strftime('%Y-%m-%d %H:%M')}_", ""]
        for m in c.messages:
            if m["kind"] in ("system", "files"):
                continue
            who = user if m["role"] == "user" else config.AGENT_META.get(m["role"], {}).get("name", m["role"])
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
