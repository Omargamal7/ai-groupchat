"""A scriptable fake ACP agent for tests: `python fake_acp_agent.py SCENARIO.json`.

Scenario keys (all optional):
  modes        list of mode ids to advertise, or null for none      (default ["auto", "chat"])
  provider     value of the "provider" config option                (default "fake-llm")
  reply        list of text chunks sent as agent_message_chunk      (default ["fake ", "reply"])
  stop         stopReason for session/prompt                        (default "end_turn")
  behavior     ok | tool_call | permission | permission_no_reject | unknown_request | hang
               | malformed_prompt | exit_in_init | malformed_init | bad_mode
  log          path of a JSON-lines file recording what the agent saw
"""

import json
import os
import re
import sys
import time

with open(sys.argv[1], encoding="utf-8") as fh:
    SCN = json.load(fh)
LOG = SCN.get("log")
BEHAVIOR = SCN.get("behavior", "ok")
MODES = SCN["modes"] if "modes" in SCN else ["auto", "chat"]


def log(**kw):
    if LOG:
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(kw) + "\n")


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def reply(mid, result):
    send({"jsonrpc": "2.0", "id": mid, "result": result})


def update(sid, **upd):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": sid, "update": upd}})


def wait_response(rid):
    for line in sys.stdin:
        msg = json.loads(line)
        log(recv=msg)
        if msg.get("id") == rid and ("result" in msg or "error" in msg):
            return msg
    sys.exit(0)


def chunks(sid):
    for text in SCN.get("reply", ["fake ", "reply"]):
        update(sid, sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})
        if SCN.get("chunk_delay"):
            time.sleep(float(SCN["chunk_delay"]))


log(hello=True, pid=os.getpid(), cwd=os.getcwd())

for line in sys.stdin:
    msg = json.loads(line)
    log(recv=msg)
    method, mid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
    sid = params.get("sessionId", "s1")

    if method == "initialize":
        if BEHAVIOR == "exit_in_init":
            sys.stderr.write("fake agent: no provider configured\n")
            sys.stderr.flush()
            sys.exit(3)
        if BEHAVIOR == "malformed_init":
            sys.stdout.write("this is not json\n")
            sys.stdout.flush()
            continue
        reply(
            mid,
            {
                "protocolVersion": 1,
                "agentCapabilities": {"sessionCapabilities": {"delete": {}, "close": {}}},
                "agentInfo": {"name": "fake-acp", "version": "9.9"},
            },
        )
    elif method == "session/new":
        result = {
            "sessionId": "s1",
            "configOptions": [
                {"id": "provider", "currentValue": SCN.get("provider", "fake-llm")},
                {"id": "model", "category": "model", "currentValue": SCN.get("current_model", "fake-model-1"), "options": [{"value": m, "name": m} for m in SCN.get("models", ["fake-model-1"])]},
            ],
        }
        if SCN.get("config_mode"):
            result["configOptions"].append({"id": "mode", "category": "mode", "currentValue": "auto",
                                            "options": [{"value": m, "name": m} for m in MODES]})
        elif MODES is not None:
            result["modes"] = {"currentModeId": "auto", "availableModes": [{"id": m, "name": m} for m in MODES]}
        reply(mid, result)
    elif method == "session/set_config_option":
        key = params["configId"]
        value = params["value"] if not SCN.get("reject_model") or key != "model" else SCN.get("current_model", "fake-model-1")
        reply(mid, {"configOptions": [{"id": key, "category": key, "currentValue": value}]})
    elif method == "session/set_mode":
        if BEHAVIOR == "bad_mode":
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": "Invalid params", "data": "no such mode"}})
        else:
            update(sid, sessionUpdate="current_mode_update", currentModeId=params.get("modeId"))
            reply(mid, {})
    elif method == "session/prompt":
        update(sid, sessionUpdate="usage_update", used=1, size=100)  # noise that must be ignored
        if BEHAVIOR == "tool_call":
            update(sid, sessionUpdate="tool_call", toolCallId="t1", title="Run shell", kind="execute", status="pending")
            chunks(sid)
            reply(mid, {"stopReason": "end_turn"})
        elif BEHAVIOR in ("permission", "permission_no_reject"):
            options = [{"optionId": "allow", "name": "Allow", "kind": "allow_once"}]
            if BEHAVIOR == "permission":
                options.append({"optionId": "deny", "name": "Deny", "kind": "reject_once"})
            send(
                {
                    "jsonrpc": "2.0",
                    "id": 9001,
                    "method": "session/request_permission",
                    "params": {"sessionId": sid, "toolCall": {"toolCallId": "t1"}, "options": options},
                }
            )
            wait_response(9001)
            chunks(sid)
            reply(mid, {"stopReason": "end_turn"})
        elif BEHAVIOR == "unknown_request":
            send({"jsonrpc": "2.0", "id": 9002, "method": "fs/read_text_file", "params": {"sessionId": sid, "path": "/etc/hostname"}})
            wait_response(9002)
            chunks(sid)
            reply(mid, {"stopReason": "end_turn"})
        elif BEHAVIOR == "mode_drift":
            update(sid, sessionUpdate="current_mode_update", currentModeId="auto")
            chunks(sid)
            reply(mid, {"stopReason": "end_turn"})
        elif BEHAVIOR == "model_drift":
            update(sid, sessionUpdate="config_option_update", configOptions=[{"id": "model", "currentValue": "paid-model"}])
            chunks(sid)
            reply(mid, {"stopReason": "end_turn"})
        elif BEHAVIOR == "review_approve":
            text = "\n".join(x.get("text", "") for x in params["prompt"])
            digest = re.search(r'"artifact_manifest_sha256"\s*:\s*"([0-9a-f]{64})"', text)
            verdict = dict(schema_version=1, artifact_manifest_sha256=digest.group(1) if digest else "",
                           verdict="approve", findings=[], checks=["Checked"])
            update(sid, sessionUpdate="agent_message_chunk", content={"type": "text", "text": json.dumps(verdict)})
            reply(mid, {"stopReason": "end_turn"})
        elif BEHAVIOR == "hang":
            time.sleep(3600)  # ignores session/cancel on purpose
        elif BEHAVIOR == "malformed_prompt":
            sys.stdout.write("{broken\n")
            sys.stdout.flush()
        else:
            chunks(sid)
            reply(mid, {"stopReason": SCN.get("stop", "end_turn")})
    elif method in ("session/delete", "session/close"):
        reply(mid, {})
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "unknown"}})

log(bye=True)
