"""HTTP server, request handler, static web UI serving, and CLI entrypoint."""

import argparse
import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import queue
import re
import secrets
import select
import signal
import socket
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

from aigc import config
from aigc.chat import room
from aigc.chat.app import App
from aigc.intelligence.memory import proposals as memory_proposals
from aigc.intelligence.memory.shared import read_memory
from aigc.storage.blindtests import blindtest_stats
from aigc.storage.chats import list_chats, search_chats
from aigc.storage.uploads import attachment_path

INDEX_HTML = Path(__file__).with_name("index.html").read_bytes().decode("utf-8")

APP = None  # set in main()
SSE_KEEPALIVE_SEC = 15.0  # overridable for tests

# The UI contains one static script; a hash permits it without enabling inline handlers.
_SCRIPT_HASH = base64.b64encode(hashlib.sha256(
    re.search(r"<script>(.*?)</script>", INDEX_HTML, re.S).group(1).encode("utf-8")
).digest()).decode("ascii")
CSP = ("default-src 'self'; style-src 'unsafe-inline'; "
       f"script-src 'sha256-{_SCRIPT_HASH}'; img-src 'self' data: blob:; "
       "object-src 'none'; base-uri 'none'; frame-ancestors 'none'")

def content_disposition(name, inline=False):
    name = re.sub(r'[\x00-\x1f\x7f"\\]', "_", str(name))
    fallback = name.encode("ascii", "replace").decode("ascii").replace("?", "_")
    return ("inline" if inline else "attachment") + f"; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"



class Handler(BaseHTTPRequestHandler):
    server_version = "AIGroupChat/" + config.VERSION
    timeout = 30

    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def log_message(self, fmt, *args):
        pass

    def _app(self):
        if APP is not None:
            return APP
        gc = sys.modules.get("groupchat")
        return getattr(gc, "APP", None) if gc is not None else None

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, bytes):
            data = body
        elif ctype.startswith("application/json"):
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        else:
            data = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _local_client(self):
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    def _valid_origin(self):
        """Reject DNS rebinding and cross-origin requests; accept numeric local IPs."""
        host = self.headers.get("Host", "")
        try:
            parsed = urlparse("http://" + host)
            if parsed.netloc != host or parsed.path or parsed.query or parsed.fragment or parsed.username:
                return False
            port = self.server.server_address[1]
            if (parsed.port or 80) != port:
                return False
            local_ip = self.connection.getsockname()[0]
            allowed = {local_ip}
            if ipaddress.ip_address(local_ip).is_loopback:
                allowed.update(("localhost", "127.0.0.1", "::1"))
            if parsed.hostname not in allowed:
                return False
            origin = self.headers.get("Origin")
            return not origin or origin == "http://" + host
        except (ValueError, TypeError, OSError):
            return False

    def _authed(self, q, app=None):
        app = app or self._app()
        tok = self.headers.get("X-Token")
        if not tok and self.command == "GET" and urlparse(self.path).path in ("/api/file", "/api/export", "/api/events"):
            tok = (q.get("t") or [""])[0]
        return secrets.compare_digest((tok or "").encode("utf-8"), app.cfg["token"].encode("utf-8"))

    def _sse_client_closed(self) -> bool:
        try:
            if self.connection.fileno() < 0:
                return True
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            peek = self.connection.recv(1, socket.MSG_PEEK)
            return peek == b""
        except (BlockingIOError, InterruptedError):
            return False
        except (AttributeError, TypeError):
            return False
        except (OSError, ValueError):
            return True

    def _handle_sse(self, app):
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        q = app.subscribe_events()
        try:
            self.wfile.write(b'event: ready\ndata: {"ok":true}\n\n')
            self.wfile.flush()
            keepalive = max(0.02, float(SSE_KEEPALIVE_SEC))
            next_keepalive = time.monotonic() + keepalive
            while True:
                shut = getattr(self.server, "_BaseServer__is_shut_down", None)
                if shut is not None and shut.is_set():
                    break
                if self._sse_client_closed():
                    break
                keepalive = max(0.02, float(SSE_KEEPALIVE_SEC))
                remaining = next_keepalive - time.monotonic()
                wait_sec = max(0.01, min(0.25, remaining if remaining > 0 else keepalive))
                try:
                    item = q.get(timeout=wait_sec)
                except queue.Empty:
                    if self._sse_client_closed():
                        break
                    if time.monotonic() >= next_keepalive:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        next_keepalive = time.monotonic() + keepalive
                    continue
                if item is None:
                    break
                ev_type, payload = item
                safe_type = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(ev_type or "state"))
                data_json = json.dumps(payload if payload is not None else {}, ensure_ascii=False, separators=(",", ":"))
                frame = f"event: {safe_type}\ndata: {data_json}\n\n".encode("utf-8")
                self.wfile.write(frame)
                self.wfile.flush()
                next_keepalive = time.monotonic() + keepalive
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError, ValueError):
            pass
        finally:
            app.unsubscribe_events(q)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if not 0 <= n <= 2_000_000:
                self.close_connection = True
                return None
            data = self.rfile.read(n)
            if len(data) != n:
                self.close_connection = True
                return None
            value = json.loads(data.decode("utf-8") or "{}")
            return value if isinstance(value, dict) else None
        except ValueError:
            self.close_connection = True
            return None

    def do_GET(self):
        if not self._valid_origin():
            return self._send(403, {"error": "Untrusted Host or Origin."})
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            return self._send(200, INDEX_HTML, "text/html; charset=utf-8", {
                "Content-Security-Policy": CSP})
        if not u.path.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        app = self._app()
        if u.path == "/api/server-proof":
            nonce = (q.get("nonce") or [""])[0]
            if self.client_address[0] not in ("127.0.0.1", "::1") or not re.fullmatch(r"[0-9a-f]{64}", nonce):
                return self._send(400, {"error": "invalid local proof challenge"})
            proof = hmac.new(app.cfg["token"].encode("utf-8"),
                             ("AIGC-SERVER-v1:" + nonce).encode("ascii"),
                             hashlib.sha256).hexdigest()
            return self._send(200, proof, "text/plain; charset=ascii")
        if not self._authed(q, app):
            return self._send(401, {"error": "Missing or wrong token. Open the link printed in the terminal."})
        if u.path == "/api/events":
            return self._handle_sse(app)
        if u.path == "/api/state":
            try:
                since = int((q.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            payload = json.dumps(app.state(since), ensure_ascii=False).encode("utf-8")
            etag = '"' + hashlib.sha256(payload).hexdigest()[:16] + '"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            return self._send(200, payload, "application/json; charset=utf-8", {"ETag": etag})
        if u.path == "/api/config":
            return self._send(200, app.public_cfg())
        if u.path == "/api/agents":
            return self._send(200, {"agents": app.agent_registry.inventory(), "error": app.agent_registry.error})
        if u.path == "/api/presets":
            return self._send(200, {"presets": app.list_presets()})
        if u.path == "/api/skills":
            return self._send(200, {"skills": app.list_skills()})
        if u.path == "/api/team/board":
            return self._send(200, {"board": app.get_team_board()})
        if u.path in ("/api/room", "/api/room/answer"):
            try:
                since, last, seq = (int((q.get(k) or ["0"])[0]) for k in ("since", "last", "seq"))
            except ValueError:
                return self._send(400, {"error": "since, last and seq must be numbers"})
            if u.path == "/api/room":
                return self._send(200, room.view(app, since=max(0, since), last=max(0, last)))
            try:
                return self._send(200, room.answer(app, seq))
            except LookupError as e:
                return self._send(404, {"error": str(e.args[0])})
        if u.path == "/api/patches":
            return self._send(200, {"patches": app.list_patches()})
        if u.path == "/api/memory":
            return self._send(200, {"text": read_memory(), "max": config.MEMORY_MAX})
        if u.path == "/api/memory/proposals":
            return self._send(200, memory_proposals.list_proposals())
        if u.path == "/api/models":
            if not app.models and not app.models_busy:
                app.refresh_models()
            return self._send(200, {"models": app.models, "busy": app.models_busy})
        if u.path == "/api/search":
            return self._send(200, {"hits": search_chats((q.get("q") or [""])[0])})
        if u.path == "/api/blindtests":
            return self._send(200, {"groups": blindtest_stats()})
        if u.path == "/api/chats":
            return self._send(200, {"chats": list_chats(), "current": app.chat.id,
                                    "room": str(app.cfg.get("room_chat") or "")})
        if u.path == "/api/file":
            chat_id, uid = (q.get("chat") or [""])[0], (q.get("id") or [""])[0]
            a = app.find_attachment(chat_id, uid) if re.fullmatch(r"[\w-]+", chat_id or "") else None
            try:
                path = attachment_path(chat_id, a) if a else None
            except ValueError:
                path = None
            if not path or not path.exists():
                return self._send(404, {"error": "file not found"})
            inline = a.get("kind") in ("image", "pdf")
            return self._send(200, path.read_bytes(), a.get("mime") or "application/octet-stream", {
                "Content-Disposition": content_disposition(a.get("name", "file"), inline)})
        if u.path == "/api/export":
            name, md = app.export_md((q.get("id") or [""])[0])
            if not md:
                return self._send(404, {"error": "chat not found"})
            return self._send(200, md, "text/markdown; charset=utf-8",
                              {"Content-Disposition": content_disposition(name)})
        if u.path == "/api/experience":
            return self._send(200, app.experience_summary())
        if u.path == "/api/usage":
            raw_w = (q.get("window_hours") or [""])[0].strip()
            if raw_w:
                try:
                    window_hours = float(raw_w)
                    if not math.isfinite(window_hours):
                        window_hours = 24.0
                except ValueError:
                    window_hours = 24.0
            else:
                window_hours = 24.0
            if window_hours > 0.0:
                window_hours = min(8760.0, window_hours)
            raw_l = (q.get("limit") or [""])[0].strip()
            if raw_l:
                try:
                    limit = int(raw_l)
                except ValueError:
                    limit = 50
            else:
                limit = 50
            limit = max(0, min(500, limit))
            return self._send(200, app.get_usage(window_hours=window_hours, limit=limit))
        if u.path == "/api/traces":
            try:
                limit = int((q.get("limit") or ["50"])[0])
            except ValueError:
                limit = 50
            return self._send(200, {"traces": app.list_traces(limit=limit)})
        if u.path == "/api/trace":
            tid = (q.get("id") or [""])[0].strip()
            if not tid:
                return self._send(400, {"error": "missing trace id"})
            tr = app.get_trace(tid)
            if tr is None:
                return self._send(404, {"error": "trace not found"})
            return self._send(200, {"trace": tr})
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        if not self._valid_origin():
            return self._send(403, {"error": "Untrusted Host or Origin."})
        u = urlparse(self.path)
        q = parse_qs(u.query)
        app = self._app()
        if not self._authed(q, app):
            return self._send(401, {"error": "Missing or wrong token."})
        remote = not self._local_client()
        if remote and not (getattr(self.server, "lan_chat", False) and u.path in ("/api/send", "/api/stop")):
            return self._send(403, {"error": "This operation is local-only. LAN chat requires explicit --lan-chat."})
        if u.path == "/api/upload":
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                self.close_connection = True
                return self._send(400, {"error": "invalid Content-Length"})
            if n <= 0 or n > config.MAX_UPLOAD:
                self.close_connection = True
                return self._send(413, {"error": f"Files must be 1 byte to {config.MAX_UPLOAD // (1024 * 1024)} MB."})
            name = unquote(self.headers.get("X-Filename") or "file")
            data = self.rfile.read(n)
            if len(data) != n:
                self.close_connection = True
                return self._send(400, {"error": "incomplete upload"})
            return self._send(200, app.save_upload(name, data))
        body = self._body()
        if body is None:
            return self._send(400, {"error": "bad request body"})
        if u.path in ("/api/send", "/api/compare"):
            attachments = body.get("attachments")
            if attachments is None:
                attachments = []
            if not isinstance(attachments, list):
                return self._send(400, {"error": "attachments must be a list"})
            ids = [str(x) for x in attachments if isinstance(x, (str, int))]
        if u.path == "/api/send":
            text = str(body.get("text") or "").strip()
            if not text and not ids:
                return self._send(400, {"error": "Empty message."})
            # An AI asking in the Room can open it while you type in another thread: don't send that text to the Room.
            seen = str(body.get("chat") or "")
            expect = seen if seen and app.chat.id == app.cfg.get("room_chat") else None
            ok, err, queued = app.send_or_queue(text, ids, "off" if remote else str(body.get("kids") or "auto"), remote=remote, allow_queue=bool(body.get("queue")), expect_chat=expect)
            return self._send(200 if ok else 409, {"ok": ok, "error": err, "queued": queued})
        if u.path.startswith("/api/room/"):
            try:
                if u.path == "/api/room/ask":
                    return self._send(200, room.ask(app, body.get("from"), body.get("to"), body.get("text")))
                if u.path == "/api/room/log":
                    return self._send(200, room.log(app, body.get("from"), body.get("text")))
                if u.path == "/api/room/open":
                    return self._send(200, room.open_room(app))
                if u.path == "/api/room/stop":
                    return self._send(200, room.stop(app))
            except room.RoomBusy as e:
                return self._send(409, {"error": str(e), "busy": True})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except OSError:
                return self._send(503, {"error": "Could not save to the Room. Check available storage and retry."})
        if u.path == "/api/queue/clear":
            remaining = app.clear_queued(body.get("id"))
            return self._send(200, {"ok": True, "remaining": remaining})
        if u.path == "/api/discuss":
            try:
                rounds = max(0, min(100, int(body.get("rounds", app.cfg.get("discuss_rounds", 1)))))
            except (TypeError, ValueError, OverflowError):
                return self._send(400, {"error": "rounds must be a number (0 = until Stop)"})
            app.update_cfg({"discuss_rounds": rounds})      # the button repeats your last choice
            ok, err = app.start_turn("", "discuss", rounds=rounds)
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/summary":
            ok, err = app.start_summary(str(body.get("aid") or app.cfg.get("summary_agent") or "claude"))
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/retry":
            try:
                seq = int(body.get("seq"))
            except (TypeError, ValueError, OverflowError):
                return self._send(400, {"error": "seq must be a message number"})
            ok, err = app.start_retry(seq, body.get("model"), body.get("effort"))
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/compare":
            ok, err = app.start_compare(str(body.get("text") or ""), ids, str(body.get("kids") or "auto"),
                                        str(body.get("aid") or ""), body.get("a"), body.get("b"))
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/vote":
            try:
                seq = int(body.get("seq"))
            except (TypeError, ValueError, OverflowError):
                return self._send(400, {"error": "seq must be a message number"})
            ok, err = app.vote(seq, str(body.get("pick") or ""))
            return self._send(200 if ok else 409, {"ok": ok, "error": err})
        if u.path == "/api/stop":
            app.stop()
            return self._send(200, {"ok": True})
        if u.path == "/api/skip":
            ok = app.skip(body.get("aid"))
            return self._send(200, {"ok": ok})
        if u.path == "/api/agents/models":
            if app.busy:
                return self._send(409, {"error": "Stop the current turn before scanning local models."})
            try:
                return self._send(200, app.agent_registry.discover_models(body.get("agent")))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except Exception:
                return self._send(503, {"error": "Agent handshake failed; no model prompt was sent."})
        if u.path == "/api/team/board/answer":
            try:
                res = app.answer_team_question(body.get("task_id"), body.get("answer"))
                return self._send(202, res)
            except RuntimeError as e:
                return self._send(409, {"ok": False, "error": str(e)})
            except (TypeError, ValueError) as e:
                return self._send(400, {"ok": False, "error": str(e)})
            except OSError:
                return self._send(503, {"ok": False, "error": "Could not save team board answer."})
        if u.path == "/api/patches/apply":
            try:
                patch_obj = app.apply_patch(body.get("patch_id"), body.get("expected_sha256"))
                return self._send(200, {"ok": True, "patch": patch_obj})
            except LookupError as e:
                return self._send(404, {"ok": False, "error": str(e)})
            except RuntimeError as e:
                return self._send(409, {"ok": False, "error": str(e)})
            except (TypeError, ValueError) as e:
                return self._send(400, {"ok": False, "error": str(e)})
            except OSError:
                return self._send(503, {"ok": False, "error": "Could not apply patch."})
        if u.path == "/api/patches/reject":
            try:
                patch_obj = app.reject_patch(body.get("patch_id"))
                return self._send(200, {"ok": True, "patch": patch_obj})
            except LookupError as e:
                return self._send(404, {"ok": False, "error": str(e)})
            except RuntimeError as e:
                return self._send(409, {"ok": False, "error": str(e)})
            except (TypeError, ValueError) as e:
                return self._send(400, {"ok": False, "error": str(e)})
            except OSError:
                return self._send(503, {"ok": False, "error": "Could not reject patch."})
        if u.path == "/api/team/auto-compose":
            q_async = str((q.get("async") or [""])[0]).strip().lower() in ("1", "true", "yes")
            is_async = q_async or (body.get("async") is True)
            try:
                res = app.auto_compose_team(body, async_mode=is_async)
                return self._send(202 if is_async else 200, res)
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
            except (TypeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            except OSError:
                return self._send(503, {"error": "Could not save auto-composed team. Check storage and retry."})
        if u.path == "/api/seats/add":
            try:
                return self._send(200, app.add_seat(body))
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
            except (TypeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            except OSError:
                return self._send(503, {"error": "Could not save seat. Check storage and retry."})
        if u.path == "/api/seats/remove":
            try:
                return self._send(200, app.remove_seat(body.get("id") or ""))
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
            except (TypeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            except OSError:
                return self._send(503, {"error": "Could not remove seat. Check storage and retry."})
        if u.path == "/api/agents/approve":
            try:
                return self._send(200, app.approve_agent(body))
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
            except (TypeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            except OSError:
                return self._send(503, {"error": "Could not save agent route. Check storage and retry."})
        if u.path == "/api/agents/revoke":
            try:
                return self._send(200, app.revoke_agent(body.get("id") or body.get("route_id") or ""))
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
            except (TypeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            except OSError:
                return self._send(503, {"error": "Could not update agent registry. Check storage and retry."})
        if u.path == "/api/panel":
            try:
                return self._send(200, {"panel": app.update_panel(body)})
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
            except (TypeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
        if u.path == "/api/brief":
            for k in ("goal", "steering"):
                if k in body and not isinstance(body[k], str):
                    return self._send(400, {"error": f"{k} must be a string"})
            return self._send(200, app.update_brief(body))
        if u.path == "/api/config":
            try:
                app.update_cfg(body)
            except (TypeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
            except OSError:
                return self._send(503, {"error": "Could not save settings. Check available storage and retry."})
            return self._send(200, app.public_cfg())
        if u.path == "/api/memory":
            t = str(body.get("text") or "")
            if len(t) > config.MEMORY_MAX:
                return self._send(400, {"error": f"Memory is over {config.MEMORY_MAX} characters. Shorten it."})
            try:
                memory_proposals.replace_memory(t)
            except OSError:
                return self._send(503, {"error": "Could not save memory. Check available storage and retry."})
            return self._send(200, {"ok": True, "text": t})
        if u.path == "/api/memory/proposals":
            pid = str(body.get("id") or "").strip()
            action = str(body.get("action") or "").strip().lower()
            text = body.get("text")
            if not pid or action not in ("accept", "reject"):
                return self._send(400, {"error": "id and action ('accept' or 'reject') are required"})
            if text is not None and not isinstance(text, str):
                return self._send(400, {"error": "text must be a string"})
            try:
                return self._send(200, memory_proposals.decide(pid, action, text))
            except LookupError as e:
                return self._send(404, {"ok": False, "error": str(e)})
            except ValueError as e:
                return self._send(400, {"ok": False, "error": str(e)})
        if u.path == "/api/health":
            app.check_health()
            return self._send(200, {"ok": True})
        if u.path == "/api/models/refresh":
            app.refresh_models()
            return self._send(200, {"ok": True})
        if u.path == "/api/new":
            try:
                ok = app.new_chat(body if "conversation_mode" in body else None)
                return self._send(200 if ok else 409, {"ok": ok})
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
            except (TypeError, ValueError) as e:
                return self._send(400, {"error": str(e)})
        if u.path == "/api/open":
            ok = app.open_chat(str(body.get("id") or ""))
            return self._send(200 if ok else 409, {"ok": ok})
        if u.path == "/api/chats/delete":
            raw_ids = body.get("ids")
            if raw_ids is None and body.get("id"):
                raw_ids = [body.get("id")]
            del_cli = bool(body.get("delete_cli_sessions", False))
            try:
                res = app.delete_chats(raw_ids, delete_cli_sessions=del_cli)
                return self._send(200, res)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
        if u.path == "/api/presets":
            try:
                return self._send(200, {"ok": True, "preset": app.save_preset(body)})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
        if u.path == "/api/presets/delete":
            try:
                return self._send(200, app.delete_preset(body.get("id")))
            except ValueError as e:
                return self._send(400, {"error": str(e)})
        if u.path == "/api/presets/deploy":
            try:
                res = app.deploy_preset(
                    body.get("id"),
                    new_chat=bool(body.get("new_chat", True)),
                    goal=str(body.get("goal") or ""),
                )
                return self._send(200, res)
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except RuntimeError as e:
                return self._send(409, {"error": str(e)})
        if u.path == "/api/review/diff":
            ok, res = app.start_diff_review(
                builder=str(body.get("builder") or ""),
                repo_dir=str(body.get("repo_dir") or ""),
                task=str(body.get("task") or ""),
                max_diff_bytes=body.get("max_diff_bytes") or 48_000,
                timeout_sec=body.get("timeout_sec") or 120.0,
                force=bool(body.get("force")),
            )
            if not ok:
                code = int(res.get("code") or 409) if isinstance(res, dict) else 409
                err = res.get("error") if isinstance(res, dict) else str(res)
                return self._send(code, {"ok": False, "error": err})
            return self._send(200, res)
        if u.path == "/api/verify":
            if not config.is_orchestration_enabled(app.cfg):
                return self._send(503, {"error": "orchestration disabled"})
            raw_seq = body.get("seq")
            if isinstance(raw_seq, bool):
                return self._send(400, {"error": "seq must be a message number"})
            try:
                seq = int(raw_seq)
            except (TypeError, ValueError, OverflowError):
                return self._send(400, {"error": "seq must be a message number"})
            reviewer = body.get("reviewer")
            if reviewer is not None:
                reviewer = str(reviewer).strip() or None
            ok, res = app.verify_message(seq, reviewer=reviewer)
            if not ok:
                code = int(res.get("code") or 409) if isinstance(res, dict) else 409
                err = res.get("error") if isinstance(res, dict) else str(res)
                return self._send(code, {"ok": False, "error": err})
            return self._send(200, res)
        if u.path == "/api/verify/feedback":
            tid = str(body.get("trace_id") or "").strip()
            fb = str(body.get("feedback") or "").strip().lower()
            if not tid or fb not in ("up", "down"):
                return self._send(400, {"error": "trace_id and feedback ('up' or 'down') are required"})
            if not app.verify_feedback(tid, fb):
                return self._send(404, {"ok": False, "error": "trace not found"})
            return self._send(200, {"ok": True, "trace_id": tid, "feedback": fb})
        return self._send(404, {"error": "not found"})


def lan_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return sorted(i for i in ips if not i.startswith("127."))


def main():
    global APP
    ap = argparse.ArgumentParser(description="AI group chat on your own ChatGPT / Google AI Pro / Claude subscriptions")
    ap.add_argument("--host", default="127.0.0.1", help="bind address (0.0.0.0 = reachable from your phone on the same Wi-Fi)")
    ap.add_argument("--lan-chat", action="store_true", help="allow remote normal-mode text chat and Stop; all other writes local-only")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--open", action="store_true", help="open the browser automatically")
    ap.add_argument("--no-print-token", action="store_true", help="omit bearer token from startup logs (launcher mode)")
    ap.add_argument("--new-token", action="store_true", help="rotate the access token")
    args = ap.parse_args()

    APP = App()
    gc = sys.modules.get("groupchat")
    if gc is not None:
        gc.APP = APP
    if args.new_token:
        APP.cfg["token"] = secrets.token_urlsafe(18)
        APP.save_cfg()
    started = APP.apply_startup_preset()
    if started:
        print(f"Startup preset: {started['name']} ({', '.join(started['participants'])})", flush=True)
    APP.check_health()
    APP.refresh_models()

    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    srv.lan_chat = args.lan_chat
    try:      # lets `aigc-room` find this server; holds no secret
        config.atomic_write_json(config.SERVER_PATH, {"port": args.port, "host": args.host, "pid": os.getpid()})
    except OSError as e:
        print(f"[warn] could not write {config.SERVER_PATH.name}: {e}", file=sys.stderr)
    tok = APP.cfg["token"]
    if args.host in ("127.0.0.1", "localhost"):
        hosts = ["127.0.0.1"]
    elif args.host == "0.0.0.0":
        hosts = ["127.0.0.1"] + lan_ips()
    else:
        hosts = [args.host]
    print(f"AI Group Chat {config.VERSION}  ·  data: {config.APP_DIR}")
    for h in hosts:
        print(f"  listening: http://{h}:{args.port}/" if args.no_print_token else f"  open: http://{h}:{args.port}/?t={tok}")
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("LAN uses plaintext HTTP. Use trusted networks or an encrypted tunnel; remote writes are restricted.")
    print("Ctrl+C to quit.", flush=True)
    if args.open:
        import webbrowser
        webbrowser.open(f"http://127.0.0.1:{args.port}/?t={tok}")
    def interrupt(signum, frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, interrupt)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        APP.close_events()
        APP.runner.stop_all()
        APP.bg_runner.stop_all()
        srv.server_close()
