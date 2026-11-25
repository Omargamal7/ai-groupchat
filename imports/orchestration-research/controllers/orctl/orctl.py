#!/usr/bin/env python3
"""orctl: Gemini-first, independent-review CLI orchestrator (read-only prototype)."""
import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "state"
DATABASE = STATE / "tasks.sqlite3"
CONFIG_PATH = ROOT / "config.json"
SECRET_KEYS = ("GEMINI_API_KEY", "GOOGLE_API_KEY", "ANTHROPIC_API_KEY",
               "OPENAI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS")

def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def setup():
    STATE.mkdir(mode=0o700, exist_ok=True)
    os.chmod(STATE, 0o700)
    db = sqlite3.connect(DATABASE)
    db.execute("""CREATE TABLE IF NOT EXISTS jobs (
        id TEXT PRIMARY KEY, task TEXT NOT NULL, status TEXT NOT NULL,
        first_provider TEXT, reviewer TEXT, created TEXT, modified TEXT,
        result TEXT, notes TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS events (
        job_id TEXT, stage TEXT, provider TEXT, started TEXT,
        duration REAL, exit_code INTEGER, usage TEXT, output TEXT)""")
    db.commit()
    try:
        os.chmod(DATABASE, 0o600)
    except OSError:
        pass
    return db

def settings():
    with CONFIG_PATH.open(encoding="utf-8") as f:
        return json.load(f)

def record_job(db, job, task, status, provider="", reviewer="", result="", notes=""):
    now = timestamp()
    db.execute("""INSERT INTO jobs(id,task,status,first_provider,reviewer,created,modified,result,notes)
       VALUES(?,?,?,?,?,?,?,?,?)
       ON CONFLICT(id) DO UPDATE SET status=excluded.status,
       reviewer=excluded.reviewer,modified=excluded.modified,
       result=excluded.result,notes=excluded.notes""",
       (job, task, status, provider, reviewer, now, now, result, notes))
    db.commit()

def record_event(db, job, stage, provider, duration, code, usage, output):
    db.execute("INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
               (job, stage, provider, timestamp(), duration, code,
                json.dumps(usage, ensure_ascii=False), output[:45000]))
    db.commit()

def is_toddle(task):
    if re.search(r"\btoddle\b", task, re.I):
        return True
    people = r"(?:alex|sam|learner|school)"
    subjects = r"(?:homeworks?|assignments?|announcements?|inbox|assessments?|deadlines?|timetable)"
    if re.search(r"\b" + people + r"\b.{0,100}\b" + subjects + r"\b", task, re.I):
        return True
    if re.search(r"\b" + subjects + r"\b.{0,100}\b" + people + r"\b", task, re.I):
        return True
    return False

def needs_confirmation(task):
    return bool(re.search(r"\b(flash|wipe|erase|delete|purchase|buy now|pay|repartition|factory reset|unlock bootloader)\b",task,re.I))

def classify(task):
    low = task.lower()
    if re.search(r"kernel|linux|termux|android|bug|debug|script|program|html|code|github|build", low):
        return "development"
    if re.search(r"toddle|homework|school|lesson|worksheet|education", low):
        return "education"
    if re.search(r"noon|amazon|price|review|headphone|earbud|buy|shopping|compare", low):
        return "shopping"
    return "general"

def cooldown_path():
    return STATE / "cooldowns.json"

def cooldowns():
    try:
        return json.loads(cooldown_path().read_text())
    except (OSError, ValueError):
        return {}

def healthy(name):
    return cooldowns().get(name, {}).get("until", 0) <= time.time()

def mark_unhealthy(name, message):
    reason = str(message)
    quota = "quota" in reason.lower() or "RESOURCE_EXHAUSTED" in reason
    match = re.search(r"Resets in (\d+)h(\d+)m(\d+)s", reason)
    seconds = (int(match[1])*3600 + int(match[2])*60 + int(match[3]) + 60) if match else (12*3600 if quota else 900)
    data = cooldowns()
    data[name] = {"until": time.time() + seconds, "reason": "QUOTA" if quota else "TIMEOUT_OR_ERROR"}
    cooldown_path().write_text(json.dumps(data, indent=2))
    os.chmod(cooldown_path(), 0o600)

def choose_reviewer(task, config):
    category = classify(task)
    preferred = config["reviewers"].get(category, "claude")
    choices = [preferred] + [x for x in config["reviewer_fallback"] if x != preferred]
    for name in choices:
        if name in config["adapters"] and healthy(name) and shutil.which(config["adapters"][name]["command"][0]):
            return name
    return None

def extract(raw):
    try:
        obj = json.loads(raw.strip())
    except (ValueError, TypeError):
        return raw.strip(), {}
    if not isinstance(obj, dict):
        return str(obj), {}
    if str(obj.get("status", "")).upper() in ("ERROR", "FAILED") or obj.get("error"):
        raise RuntimeError("Provider reported failure: " + str(obj.get("error") or obj.get("message") or "unknown")[:500])
    usage = obj.get("stats") or obj.get("usage") or obj.get("usage_metadata") or {}
    result = obj.get("result") or obj.get("response") or obj.get("text") or obj.get("content")
    if isinstance(result, list):
        result = "\n".join(str(v.get("text", v)) if isinstance(v, dict) else str(v) for v in result)
    if isinstance(result, dict):
        result = json.dumps(result, ensure_ascii=False)
    return str(result or raw).strip(), usage

def parse_json(text):
    try:
        return json.loads(text)
    except ValueError:
        pass
    match = re.search(r"\`\`\`(?:json)?\s*(\{.*?\})\s*\`\`\`", text, flags=re.S|re.I)
    if match:
        try:
            return json.loads(match.group(1))
        except ValueError:
            pass
    start = text.find("{")
    if start >= 0:
        try:
            return json.JSONDecoder().raw_decode(text[start:])[0]
        except ValueError:
            pass
    return None

def run_adapter(db, job, stage, name, prompt, cfg):
    adapter = cfg["adapters"][name]
    command = list(adapter["command"]) + [prompt]
    if not shutil.which(command[0]):
        raise RuntimeError(f"{name} missing executable: {command[0]}")
    env = os.environ.copy()
    if cfg.get("subscription_only", True):
        for key in SECRET_KEYS:
            env.pop(key, None)
    started = time.monotonic()
    try:
        with tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as out_file, \
             tempfile.TemporaryFile(mode="w+t", encoding="utf-8") as err_file:
            done = subprocess.run(command, cwd=ROOT, stdout=out_file, stderr=err_file, text=True,
                                  timeout=adapter.get("timeout_seconds", cfg.get("timeout_seconds", 180)),
                                  env=env, stdin=subprocess.DEVNULL)
            out_file.seek(0)
            raw = out_file.read().strip()
            err_file.seek(0)
            err = err_file.read().strip()
        duration = round(time.monotonic() - started, 2)
        value, usage = extract(raw)
        record_event(db, job, stage, name, duration, done.returncode, usage, value)
        if done.returncode != 0:
            raise RuntimeError(f"{name} exited {done.returncode}: {err[-800:] or value[-800:]}")
        if not value:
            raise RuntimeError(f"{name} returned an empty result: {err[-500:]}")
        return value
    except subprocess.TimeoutExpired:
        duration = round(time.monotonic() - started, 2)
        record_event(db, job, stage, name, duration, 124, {}, "timeout")
        raise RuntimeError(f"{name} timed out after {duration}s")

def policy_text():
    try:
        return (ROOT / 'skills/control-unit/CORE.md').read_text(encoding='utf-8')[:1100]
    except OSError:
        return 'Require independent review, track separate quota pools, and avoid unsupported claims.'

def first_prompt(task, correction=None):
    correction_note = ""
    if correction:
        correction_note = "\nREVIEW FEEDBACK TO ADDRESS:\n" + correction[:4500] + "\n"
    return (
        "Control-unit skill:\n" + policy_text() + "\n" +
        "You are the FIRST-PASS worker in a multi-agent controller. "
        "Stay within read-only operations; do not modify local files, websites or devices. "
        "Find supporting evidence where available. Be transparent if you cannot access live data. "
        "Never claim an external action was completed unless verified. "
        "Keep evidence concise, include source URLs where available. "
        "Return JSON with keys: summary (string), evidence (array), uncertainty (array), "
        "actions_taken (array), needs_followup (boolean). No Markdown fences.\n"
        "TASK:\n" + task[:6500] + correction_note
    )

def review_prompt(task, first_result):
    return (
        "Control-unit skill:\n" + policy_text() + "\n" +
        "You are an INDEPENDENT CRITICAL REVIEWER. Evaluate the first-pass answer "
        "against the ORIGINAL task. Do not assume claims are true just because another AI wrote them. "
        "Use your own knowledge and evidence, and point out unsupported assertions. "
        "You must not change files or execute external actions. "
        "Return ONLY JSON with keys verdict (APPROVE, REVISE or ESCALATE), "
        "reason (short string), corrections (array), confidence (low, medium, high), "
        "verified (array). APPROVE only if the result is adequately supported; "
        "when live facts can't be checked, require transparent uncertainty.\n"
        "ORIGINAL TASK:\n" + task[:6500] +
        "\nFIRST-PASS RESULT:\n" + first_result[:13000]
    )

def execute(db, task, dry_run=False, job_id=None, first_pass_result=None, review_result_override=None, reviewer_override=None):
    cfg = settings()
    first = cfg["first_pass"]
    job = job_id or uuid.uuid4().hex[:12]
    if is_toddle(task):
        note = ("Toddle requires ChatGPT built-in browser + Continue with Google. "
                "No Gemini/CLI/alternate login permitted. Pending authenticated browser handoff.")
        record_job(db, job, task, "WAITING_GPT_BROWSER", first, notes=note)
        print(json.dumps({"job":job, "status":"WAITING_GPT_BROWSER", "message":note},indent=2))
        return 3
    reviewer = reviewer_override if review_result_override is not None else choose_reviewer(task, cfg)
    if not reviewer:
        print(json.dumps({"status":"BLOCKED", "message":"No installed independent reviewer"}))
        return 4
    plan = {"job":job,"first":first,"first_quota_pool":cfg["adapters"][first]["quota_pool"],
            "reviewer":reviewer,"review_quota_pool":cfg["adapters"][reviewer]["quota_pool"],
            "category":classify(task),"risk":"approval-needed" if needs_confirmation(task) else "read-only"}
    if dry_run:
        print(json.dumps({"dry_run":True, "plan":plan}, indent=2))
        return 0
    record_job(db, job, task, "FIRST_PASS", first, reviewer)
    print(f"[{job}] Gemini first pass via {first} ({plan['first_quota_pool']})",flush=True)
    try:
        if first_pass_result is None:
            initial = run_adapter(db, job, "first_pass", first, first_prompt(task), cfg)
        else:
            initial = first_pass_result
            print(f"[{job}] Reusing recorded Gemini first pass; no new Gemini call",flush=True)
        record_job(db, job, task, "REVIEW", first, reviewer, initial)
        review_errors = []
        for candidate in [reviewer] + [x for x in cfg["reviewer_fallback"] if x != reviewer]:
            cached = review_result_override is not None and candidate == reviewer
            if (not cached and not healthy(candidate)) or not shutil.which(cfg["adapters"][candidate]["command"][0]):
                continue
            print(f"[{job}] Independent review via {candidate}",flush=True)
            try:
                if review_result_override is not None:
                    response = review_result_override
                    review_result_override = None
                    print(f"[{job}] Reusing recorded reviewer verdict; no duplicate review call",flush=True)
                else:
                    response = run_adapter(db, job, "review", candidate, review_prompt(task, initial), cfg)
                verdict = parse_json(response)
                if not isinstance(verdict, dict) or str(verdict.get("verdict","")).upper() not in ("APPROVE","REVISE","ESCALATE"):
                    raise RuntimeError("reviewer did not produce a valid structured verdict")
                reviewer = candidate
                record_job(db, job, task, "REVIEW", first, reviewer, initial)
                break
            except RuntimeError as error:
                review_errors.append(f"{candidate}: {error}")
                mark_unhealthy(candidate, str(error))
                print(f"[{job}] Reviewer unavailable: {candidate}; trying fallback",flush=True)
        else:
            raise RuntimeError("No reviewer succeeded: " + "; ".join(review_errors))
        status = str(verdict["verdict"]).upper()
        final = initial
        if status == "REVISE":
            print(f"[{job}] Reviewer requested correction; returning to Gemini",flush=True)
            record_job(db, job, task, "CORRECTING", first, reviewer, initial, json.dumps(verdict))
            final = run_adapter(db, job, "correction", first,
                                first_prompt(task, json.dumps(verdict)), cfg)
            response = run_adapter(db, job, "re_review", reviewer, review_prompt(task, final), cfg)
            verdict = parse_json(response)
            if not isinstance(verdict,dict) or verdict.get("verdict") != "APPROVE":
                status = "NEEDS_ATTENTION"
            else:
                status = "APPROVE"
        elif status == "ESCALATE":
            status = "NEEDS_ATTENTION"
        else:
            status = "APPROVE"
        if needs_confirmation(task):
            status = "PENDING_ACTION_APPROVAL" if status == "APPROVE" else status
        result = {"job":job,"status":status,"first_pass":first,"reviewer":reviewer,
                  "result":parse_json(final) or final,"review":verdict,
                  "quota_pools":[plan["first_quota_pool"],cfg["adapters"][reviewer]["quota_pool"]]}
        record_job(db, job, task, status, first, reviewer, json.dumps(result), json.dumps(verdict))
        print(json.dumps(result, indent=2, ensure_ascii=False))
        return 0 if status == "APPROVE" else 2
    except Exception as exc:
        if "initial" in locals():
            result = {"job":job,"status":"NEEDS_REVIEW","unverified_first_pass":parse_json(initial) or initial,
                      "reviewer_attempted":reviewer,"error":str(exc)}
            record_job(db,job,task,"NEEDS_REVIEW",first,reviewer,json.dumps(result),str(exc))
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return 2
        record_job(db, job, task, "FAILED", first, reviewer, notes=str(exc))
        print(json.dumps({"job":job,"status":"FAILED","error":str(exc)},ensure_ascii=False))
        return 1

def main():
    parser = argparse.ArgumentParser(description="Gemini-first, independently reviewed local orchestrator")
    sub = parser.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="Run a new task")
    run.add_argument("task")
    run.add_argument("--dry-run", action="store_true")
    sub.add_parser("doctor")
    sub.add_parser("usage")
    sub.add_parser("health")
    show = sub.add_parser("show", help="Print saved result without consuming model quota")
    show.add_argument("job")
    resume = sub.add_parser("resume", help="Retry review using saved first-pass result")
    resume.add_argument("job")
    status = sub.add_parser("status")
    status.add_argument("--limit", type=int, default=10)
    args = parser.parse_args()
    db = setup()
    cfg = settings()
    if args.cmd == "doctor":
        print(json.dumps({"first_pass":cfg["first_pass"],"adapters":{
            k:{"present":bool(shutil.which(v["command"][0])),"quota_pool":v["quota_pool"],
               "command":v["command"][0]} for k,v in cfg["adapters"].items()},
            "toddle":"ChatGPT built-in browser only"},indent=2))
        return 0
    if args.cmd == "health":
        now = time.time()
        print(json.dumps({name:{"ready":info.get("until",0) <= now,
               "cooldown_minutes":max(0,round((info.get("until",0)-now)/60,1)),
               "reason":info.get("reason","")} for name,info in cooldowns().items()},indent=2))
        return 0
    if args.cmd == "usage":
        pools = {}
        for provider,blob in db.execute("SELECT provider,usage FROM events"):
            info = cfg["adapters"].get(provider, {})
            pool = info.get("quota_pool","unknown")
            entry = pools.setdefault(pool,{"calls":0,"uncached_input_tokens":0,
                                           "cache_read_tokens":0,"cache_creation_tokens":0,
                                           "output_tokens":0,"processed_tokens":0,
                                           "unreported_calls":0,"remaining_quota":"unknown"})
            entry["calls"] += 1
            try:
                u = json.loads(blob)
                if not isinstance(u,dict) or not ("input_tokens" in u or "output_tokens" in u):
                    entry["unreported_calls"] += 1
                    continue
                base = int(u.get("input_tokens") or 0)
                cache_read = int(u.get("cache_read_input_tokens") or u.get("cache_read_tokens") or 0)
                cache_create = int(u.get("cache_creation_input_tokens") or 0)
                output_count = int(u.get("output_tokens") or 0)
                if "cache_read_input_tokens" in u or "cache_creation_input_tokens" in u:
                    normalized_input = base + cache_read + cache_create
                else:
                    normalized_input = base
                entry["uncached_input_tokens"] += max(0, normalized_input - cache_read)
                entry["cache_read_tokens"] += cache_read
                entry["cache_creation_tokens"] += cache_create
                entry["output_tokens"] += output_count
                entry["processed_tokens"] += normalized_input + output_count
            except (ValueError,TypeError,AttributeError):
                entry["unreported_calls"] += 1
        print(json.dumps({"usage_by_pool":pools,
              "note":"Reported tokens are NOT subscription quota remaining."},indent=2))
        return 0
    if args.cmd == "show":
        row = db.execute("SELECT status,result,notes FROM jobs WHERE id=?",(args.job,)).fetchone()
        if not row:
            print(json.dumps({"error":"Unknown job"}))
            return 4
        try:
            result = json.loads(row[1]) if row[1] else None
        except ValueError:
            result = row[1]
        print(json.dumps({"job":args.job,"status":row[0],"result":result,"notes":row[2]},indent=2,ensure_ascii=False))
        return 0
    if args.cmd == "resume":
        row = db.execute("SELECT task,status FROM jobs WHERE id=?",(args.job,)).fetchone()
        if row and row[1] in ("APPROVE","PENDING_ACTION_APPROVAL"):
            print(json.dumps({"job":args.job,"status":row[1],"message":"Already completed; use orctl show JOB_ID"}))
            return 0
        saved = db.execute("SELECT output FROM events WHERE job_id=? AND stage=? AND exit_code=0 ORDER BY rowid DESC LIMIT 1",(args.job,"first_pass")).fetchone()
        if not row or not saved:
            print(json.dumps({"status":"BLOCKED","reason":"No saved successful Gemini first pass for job"}))
            return 4
        saved_review = db.execute("SELECT provider,output FROM events WHERE job_id=? AND stage IN (?,?,?) AND exit_code=0 ORDER BY rowid DESC LIMIT 1",
                                  (args.job,"review","review_retry","review_probe")).fetchone()
        return execute(db,row[0],job_id=args.job,first_pass_result=saved[0],
                       review_result_override=saved_review[1] if saved_review else None,
                       reviewer_override=saved_review[0] if saved_review else None)
    if args.cmd == "status":
        rows = db.execute("SELECT id,status,first_provider,reviewer,modified,substr(task,1,90) FROM jobs ORDER BY created DESC LIMIT ?",(args.limit,)).fetchall()
        for r in rows:
            print(" | ".join(str(x or "") for x in r))
        return 0
    if args.cmd == "run":
        return execute(db,args.task,args.dry_run)
    return 1

if __name__ == "__main__":
    sys.exit(main())
