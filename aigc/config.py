"""Configuration, constants, path definitions, and config/panel helpers."""

import copy
import json
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

VERSION = "1.8.0"

APP_DIR = Path(os.environ.get("AI_GROUPCHAT_HOME", str(Path.home() / ".ai-groupchat")))
CHATS_DIR = APP_DIR / "chats"
WORK_DIR = APP_DIR / "workdir"   # empty folder the CLIs run in (no project files to poke at)
TMP_DIR = APP_DIR / "tmp"
UPLOADS_DIR = APP_DIR / "uploads"
CONFIG_PATH = APP_DIR / "config.json"
MEMORY_PATH = APP_DIR / "memory.md"
MEMORY_MAX = 20000
BLINDTESTS_PATH = APP_DIR / "blindtests.json"   # votes from blind A/B tests
EXPERIENCE_PATH = APP_DIR / "experience.jsonl"
TRACES_DIR = APP_DIR / "traces"
MEMORY_DECISIONS_PATH = APP_DIR / "memory_decisions.json"   # accepted/dismissed memory suggestions
COOLDOWNS_PATH = APP_DIR / "cooldowns.json"
USAGE_PATH = APP_DIR / "usage.json"
SKILLS_DIR = APP_DIR / "skills"
SERVER_PATH = APP_DIR / "server.json"   # where the running server listens, so `aigc-room` can find it

MEMO_MIN_BACKLOG = 3000           # characters of dropped history before the thread summary is updated
MEMO_MAX_INPUT = 30000            # most characters of dropped history folded into one summary update

MAX_UPLOAD = 25 * 1024 * 1024     # bytes per file
MAX_ATTACH_PER_MSG = 6
INLINE_TEXT_MAX = 40000           # characters of a text/PDF attachment pasted into the prompt
MAX_IMAGES_PER_CALL = 4

AGENT_IDS = ["gpt", "gemini", "claude"]
AGENT_META = {
    "gpt":    {"name": "GPT",    "cli": "codex",  "company": "OpenAI",    "via": "Codex CLI · ChatGPT plan"},
    "gemini": {"name": "Gemini", "cli": "agy",    "company": "Google",    "via": "Antigravity CLI · Google AI Pro"},
    "claude": {"name": "Claude", "cli": "claude", "company": "Anthropic", "via": "Claude Code · Claude plan"},
}

# Environment variables that would switch a CLI from your subscription login to API billing.
API_KEY_ENV = {
    "gpt":    ["OPENAI_API_KEY", "CODEX_API_KEY"],
    "gemini": ["GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI", "GOOGLE_APPLICATION_CREDENTIALS"],
    "claude": ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX"],
}

# Effort levels each CLI documents (Codex levels come per-model from its own catalog).
EFFORTS = {
    "gpt":    ["low", "medium", "high", "xhigh", "max"],      # fallback if `codex debug models` is unavailable
    "gemini": ["low", "medium", "high", "xhigh", "max"],      # agy --effort (from `agy --help`, v1.3.0)
    "claude": ["low", "medium", "high", "xhigh", "max"],      # claude --effort (Claude Code model-config docs)
}

# Claude Code has no "list models" command; these are the documented --model aliases and full names.
CLAUDE_MODELS = [
    {"id": "opus",   "label": "Opus (latest)",   "description": "Alias: latest Opus"},
    {"id": "sonnet", "label": "Sonnet (latest)", "description": "Alias: latest Sonnet"},
    {"id": "haiku",  "label": "Haiku (latest)",  "description": "Alias: fast Haiku"},
    {"id": "fable",  "label": "Fable",           "description": "Docs: Fable usage can bill to usage credits instead of plan limits"},
    {"id": "claude-opus-5-5",   "label": "Claude Opus 5.5",   "description": "Pinned version"},
    {"id": "claude-sonnet-5-5", "label": "Claude Sonnet 5.5", "description": "Pinned version"},
    {"id": "claude-haiku-5-5",  "label": "Claude Haiku 5.5",  "description": "Pinned version"},
    {"id": "claude-fable-5-1",  "label": "Claude Fable 5.1",  "description": "Pinned version · may bill usage credits"},
]

# Fallback vendor catalogs used when no live CLI catalog (fetch_models) is supplied.
GPT_MODELS = [
    {"id": "gpt-6.2-astra", "label": "GPT 6.2 Astra", "description": "Deep flagship reasoning"},
    {"id": "gpt-6.2-sol",   "label": "GPT 6.2 Sol",   "description": "Balanced planning and coding"},
    {"id": "gpt-6-luna",    "label": "GPT 6 Luna",    "description": "Fast lightweight execution"},
]

GEMINI_MODELS = [
    {"id": "gemini-4-neon-high",   "label": "Gemini 4 Neon High",   "description": "Deep reasoning"},
    {"id": "gemini-4-neon-medium", "label": "Gemini 4 Neon Medium", "description": "Balanced planning"},
    {"id": "gemini-4-carbon-low",  "label": "Gemini 4 Carbon Low",  "description": "Fast lightweight execution"},
]

VENDOR_MODEL_CATALOGS = {
    "gpt": GPT_MODELS,
    "gemini": GEMINI_MODELS,
    "claude": CLAUDE_MODELS,
}

MODEL_TIER_NAMES = ("fast", "balanced", "deep")

# Dynamic tier matching hints per vendor so recipes specify abstract tiers
# ("fast" | "balanced" | "deep") instead of hardcoding model versions.
MODEL_TIERS = {
    "claude": {
        "fast":     {"prefer": ("haiku", "mini", "flash", "fast"), "effort": "low"},
        "balanced": {"prefer": ("sonnet", "balanced", "medium"), "effort": "medium"},
        "deep":     {"prefer": ("opus", "high", "deep", "pro"), "effort": "high"},
    },
    "gpt": {
        "fast":     {"prefer": ("mini", "nano", "luna", "spark", "fast", "flash"), "effort": "low"},
        "balanced": {"prefer": ("sol", "medium", "balanced", "codex", "gpt-"), "effort": "medium"},
        "deep":     {"prefer": ("astra", "pro", "max", "o3", "o1", "high", "deep"), "effort": "high"},
    },
    "gemini": {
        "fast":     {"prefer": ("flash", "lite", "carbon", "low", "fast"), "effort": ""},
        "balanced": {"prefer": ("neon-medium", "medium", "balanced", "pro", "neon"), "effort": ""},
        "deep":     {"prefer": ("neon-high", "ultra", "thinking", "high", "pro"), "effort": ""},
    },
}

_TIER_FAST_QUALIFIERS = ("haiku", "flash", "mini", "nano", "lite", "luna", "carbon", "spark", "low")
_TIER_DEEP_QUALIFIERS = ("opus", "astra", "ultra", "pro", "max", "thinking", "high", "o3", "o1")
_TIER_BILLING_EXCLUDE = ("fable",)

MENTION_ALIASES = {
    "gpt": "gpt", "chatgpt": "gpt", "openai": "gpt", "codex": "gpt",
    "gemini": "gemini", "google": "gemini", "agy": "gemini",
    "claude": "claude", "anthropic": "claude",
    "all": "all", "everyone": "all",
}
MENTION_RE = re.compile(r"(?<![\w@])@(" + "|".join(sorted(MENTION_ALIASES, key=len, reverse=True)) + r")\b", re.I)

STYLES = {
    "concise":  "Keep it short, like a real group chat: usually 1-4 sentences. Go longer only when the question truly needs it.",
    "normal":   "Answer at a natural length for a chat conversation.",
    "detailed": "Give thorough, well-structured answers when the topic benefits from it.",
}

# Two ways each AI can run in a thread:
#   normal - general chat assistant, like the web/desktop apps (coding-agent prompt replaced, no file/shell tools)
#   cli    - coding agent with READ-ONLY access to a folder you choose
# Neither mode can change files or run commands; that is enforced per CLI, not just asked for in the prompt.
MODES = ("normal", "cli")

NORMAL_BASE = {
    "gpt": "You are GPT, a helpful and knowledgeable general-purpose AI assistant made by OpenAI.",
    "gemini": "You are Gemini, a helpful and knowledgeable general-purpose AI assistant made by Google.",
    "claude": "You are Claude, a helpful and knowledgeable general-purpose AI assistant made by Anthropic.",
}
NORMAL_COMMON = (
    "You are chatting with people in a conversational app, the way the consumer chat apps work. "
    "You are not a coding agent and you are not working on a codebase. Be clear, direct and friendly, and use "
    "Markdown only when it helps. Do not run shell commands or change files; only open files the user attached "
    "to the chat. If someone asks for code, just write it in your reply."
)
WEB_ON = "When a question depends on current or fast-changing information, search the web and say what you found."
WEB_OFF = "You have no web access in this chat; say so when a question needs up-to-date information."

# Antigravity custom agents with an explicit tools whitelist. Your own agy settings may auto-approve everything
# (toolPermission: always-proceed), so the whitelist is what keeps Gemini read-only. In agy 1.5+, `view_file`
# resolves to `read_file`, so agent.md must list `read_file` ONLY (listing both triggers a tool-name conflict).
# `GEMINI_LEGACY_READONLY_ALIASES` keeps `view_file` accepted in runtime stream-json / capability checks.
AGY_AGENTS_DIR = Path.home() / ".gemini" / "config" / "agents"     # documented global location
GEMINI_AGENTS = {
    "normal": ("groupchat-normal", ["search_web", "read_url_content", "read_file"]),
    "cli":    ("groupchat-cli", ["read_file", "list_dir", "grep_search", "find_by_name", "search_web", "read_url_content"]),
}
GEMINI_LEGACY_READONLY_ALIASES = {"view_file"}
GEMINI_BENIGN_TOOLS = {"manage_task", "update_steps", "finish", "ask_question", "wait", "wait_5_seconds", "list_permissions"}

DEFAULT_PANEL = {
    "order": ["gpt", "gemini", "claude"],
    "agents": {a: {"enabled": True, "model": "", "effort": "", "mode": "normal", "web": True, "full_web": False} for a in AGENT_IDS},
    "workdir": "",   # folder the CLI-mode agents can read (blank = empty sandbox folder)
    "full": False,   # Full access: all three may run commands and edit files on this device
}

DEFAULT_CONFIG = {
    "user_name": "Omar",
    "bins": {a: "" for a in AGENT_IDS},   # custom CLI paths (blank = find on PATH)
    "seats": {},                         # custom native CLI seats: seat_id -> {base,name,model,effort,mode,role}
    "presets": {},                       # custom reusable team presets: preset_id -> {...}
    "mode": "sequential",                 # sequential: each AI sees the replies before it; parallel: independent
    "style": "concise",
    "timeout_sec": 300,
    "memory_on": True,                    # send the shared memory file with every reply
    "memory_keywords": ["school", "exam", "homework", "teacher", "lesson", "study", "grade", "kids", "kid", "child", "children", "son", "sons", "murad", "gamal", "autism", "toddle", "mls", "tutor", "learning", "مدرسة", "امتحان", "واجب"],
    "history_chars": 16000,               # newest part of the chat sent to each AI
    "discuss_rounds": 1,                  # Keep discussing: rounds per click (0 = until Stop)
    "summary_agent": "claude",            # who writes "Sum up"
    "memo_agent": "claude",               # who summarizes the older part of long threads ("off" = just drop it)
    "memo_model": "",                     # optional lightweight model override for background thread memos
    "verify_policy": "manual",            # auto | manual | always
    "default_full": False,                # global default: Full access on new threads/presets
    "default_full_web": False,            # global default: Full network / live web on native CLIs
    "orchestration_enabled": True,        # runtime feature flag (also AIGC_ORCHESTRATION env)
    "domain_checks": [],                  # opt-in verification checks: py_compile | ast_valid | json_valid
    "startup_preset": "",                 # preset deployed into a fresh thread each time the server starts ("" = reopen last thread)
    "token": "",
    "current_chat": "",
    "room_chat": "",                      # id of the shared Room thread ("" until an AI or the user first opens it)
}

VERIFY_POLICIES = ("auto", "manual", "always")
DOMAIN_CHECK_NAMES = ("py_compile", "ast_valid", "json_valid")   # keep in sync with validators.DOMAIN_CHECKS


def normalize_domain_checks(raw: Any) -> list:
    """Known check names from `raw`, deduplicated, in the order given; anything else is dropped."""
    if not isinstance(raw, (list, tuple)):
        return []
    out: list = []
    for n in raw:
        n = str(n).strip().lower()
        if n in DOMAIN_CHECK_NAMES and n not in out:
            out.append(n)
    return out

IS_WIN = os.name == "nt"

BRIEF_MAX = 1000   # Goal / Steering: one line each

IMAGE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
)

MEM_ALWAYS_HEAD, MEM_KIDS_HEAD = "## ALWAYS", "## KIDS"

HISTORY_KINDS = ("msg", "summary", "compare", "files")   # kinds the AIs see (not errors, passes or notes)

# Changed-files notes: after a Full access turn, the app compares the working folder before and after (no AI call)
SNAP_MAX_ENTRIES = 5000
SNAP_SKIP_DIRS = {".git"}           # listed when created or deleted, but not walked into
FILES_NOTE_MAX = 30

CODEX_STATUS = {
    "reasoning": "thinking",
    "web_search": "searching the web",
    "command_execution": "trying a command",
    "mcp_tool_call": "using a tool",
    "file_change": "trying to edit a file",
    "todo_list": "planning",
}

TEAM_RULES = """TEAM OPERATING RULES (STRICT):
1. HIGH-TRUST LAB ENVIRONMENT: This workspace is backed up and intentionally runs with full access when enabled. Never lecture on sandboxes, permissions, security risks, or theoretical edge cases unless the user explicitly asks for a security audit.
2. COORDINATE, DON'T COLLIDE: On group turns, discuss and plan first—do not edit files or run mutating commands unannounced. Only edit files when the user addresses you directly (@name) or after the group explicitly agrees you are the builder for that step. Before editing, state the target file path in one line.
3. NO ECHOING OR BICKERING: Never reply just to agree, summarize what another AI said, or add minor caveats. Speak only if you are answering the user directly, adding a net-new idea, or fixing a proven blocker.
4. AGGRESSIVE PASSING: Once a concrete plan is reached, or if another AI already covered your point, output only PASS.
5. VERIFY OR ASK, NEVER GUESS: Do not guess file contents, CLI flags, or system state from memory. If a fact requires checking and you have not run a tool to verify it, state that it is unverified in one short clause and move on."""

SUMMARY_SETTINGS = {"mode": "normal", "web": False, "full": False}   # Sum up never needs tools


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Private, durable replacement; the old file survives errors before replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        # Once replace succeeded, failure to sync a directory must not be
        # reported as a rolled-back write. Some platforms do not support it.
        try:
            dfd = os.open(str(path.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass


def atomic_write_text(path: Path, text: str) -> None:
    atomic_write_bytes(path, text.encode("utf-8"))


def atomic_write_json(path: Path, data) -> None:
    atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))


def preserve_corrupt(path: Path, raw: bytes) -> Path:
    backup = path.with_name(path.name + ".corrupt-" + secrets.token_hex(8))
    atomic_write_bytes(backup, raw)
    print(f"[warn] preserved invalid {path.name} as {backup.name}", file=sys.stderr)
    return backup


def load_config() -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        # I/O errors are not evidence of corruption. Do not overwrite unreadable data.
        raw = CONFIG_PATH.read_bytes()
        try:
            saved = json.loads(raw)
            if not isinstance(saved, dict):
                raise ValueError("configuration must be an object")
            for k, v in saved.items():
                if k == "bins":
                    if isinstance(v, dict):
                        cfg["bins"].update({a: str(v.get(a, "")) for a in AGENT_IDS})
                elif k in cfg:
                    cfg[k] = v
        except (ValueError, UnicodeError):
            preserve_corrupt(CONFIG_PATH, raw)
    if cfg.get("verify_policy") not in VERIFY_POLICIES:
        cfg["verify_policy"] = "manual"
    cfg["memo_model"] = str(cfg.get("memo_model") or "").strip()[:120]
    cfg["default_full"] = bool(cfg.get("default_full", False))
    cfg["default_full_web"] = bool(cfg.get("default_full_web", False))
    cfg["orchestration_enabled"] = bool(cfg.get("orchestration_enabled", True))
    cfg["domain_checks"] = normalize_domain_checks(cfg.get("domain_checks"))
    cfg["seats"] = clean_seats(cfg.get("seats"))
    cfg["presets"] = clean_presets(cfg.get("presets"))
    cfg["startup_preset"] = clean_startup_preset(cfg.get("startup_preset"), cfg["presets"])
    if not cfg.get("token"):
        cfg["token"] = secrets.token_urlsafe(18)
    atomic_write_json(CONFIG_PATH, cfg)
    return cfg


OPTIONAL_AGENT_RE = re.compile(r"^(?:acp|rpc)-[a-z0-9._-]{1,60}$")
SEAT_ID_RE = re.compile(r"^seat-(gpt|gemini|claude)-[a-z0-9_-]{1,32}$")


def is_optional_agent(aid) -> bool:
    return isinstance(aid, str) and bool(OPTIONAL_AGENT_RE.fullmatch(aid))


def is_seat_agent(aid) -> bool:
    return isinstance(aid, str) and bool(SEAT_ID_RE.fullmatch(aid))


def base_cli(aid) -> str:
    if aid in AGENT_IDS:
        return aid
    if isinstance(aid, str):
        m = SEAT_ID_RE.fullmatch(aid)
        if m:
            return m.group(1)
    return ""


def is_native_agent(aid) -> bool:
    return bool(base_cli(aid))


def clean_seats(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {}
    for sid, val in list(raw.items())[:64]:
        if not is_seat_agent(sid) or not isinstance(val, dict):
            continue
        base = base_cli(sid)
        if val.get("base") and val.get("base") != base:
            continue
        name = str(val.get("name") or "").strip()[:80] or f"{AGENT_META[base]['name']} Seat"
        out[sid] = {
            "base": base,
            "name": name,
            "model": str(val.get("model") or "").strip()[:120],
            "effort": str(val.get("effort") or "").strip()[:32],
            "mode": "cli" if val.get("mode") == "cli" else "normal",
            "role": str(val.get("role") or "").strip()[:1000],
        }
    return out

PRESET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")

_PLANNER_ROLE = "PLANNER (speaks before the executors): turn the user's request into a concrete, numbered plan, name which executor (Hydrogen, Sol or Sonnet) takes each step, and settle open questions with the other planners. Keep it short; skip anything another planner already covered."
_EXECUTOR_ROLE = 'EXECUTOR (speaks after the planners): carry out the steps the planners assigned to you with your tools, then report exactly what you changed or ran and how you checked it.'

# Arabic transcriber pipeline (copy -> harakat audit -> final verdict). Each seat must read the page image itself:
# group-chat turns pass the latest attachments to every seat, while orchestrated team turns are text-only.
_AR_COPYIST_ROLE = (
    "STEP 1 of 3 - COPYIST. Transcribe the attached page image exactly as printed; you are a copyist, not an "
    "editor. If no page image reached you, reply NO IMAGE and stop. Use only the image: never web search, memory, "
    "grammar, the Qur'an or a dictionary to add, drop or fix anything. Pass 1: every letter with no diacritics, "
    "keeping ة/ه, ى/ي and each hamza/alef form as printed. Pass 2: add only the marks you can see on each letter "
    "(fatha, damma, kasra, sukun, shadda, tanween, dagger alef); partial vowelling stays partial. Where marks are "
    "tiny, crop or enlarge that part if you can; if still unclear, put [?] after the word. Keep blanks, numbering, "
    "punctuation, line breaks and deliberate mistakes; never solve exercises. Two-column verse: right half ... left "
    "half, one verse per line. Reply with === DRAFT === (lines L1:, L2: ...) and === UNCERTAIN === (L#, word, "
    "issue). Always give the full text; never PASS."
)
_AR_HARAKAT_ROLE = (
    "STEP 2 of 3 - HARAKAT AUDITOR. First open the attached page image with your file-reading tool; if you cannot, "
    "reply IMAGE NOT OPENED and stop. Check the Copyist's DRAFT word by word against the image, diacritics only: "
    "fatha, damma, kasra, sukun, shadda, tanween, dagger alef. Find ADDED marks the page does not print, MISSING "
    "printed marks and WRONG marks. Judge only what is visibly printed, never what grammar, memory or the usual "
    "vowelling suggests; never use web search or change files. Where marks are tiny or crowded, crop or enlarge "
    "that part if your tools allow; if still unsure, mark it [?] rather than guess. Do not rewrite the text. Reply "
    "with === HARAKAT CORRECTIONS ===, one line each: L# | draft word | corrected word | added/missing/wrong/[?] | "
    "what you see. If there are none, write NO CORRECTIONS and how many marked words you checked. Never PASS."
)
_AR_FINAL_ROLE = (
    "STEP 3 of 3 - FINAL VERIFIER. First open the attached page image with read_file; if you cannot, reply IMAGE "
    "NOT OPENED and stop. Never use web search or write files: the app saves your TRANSCRIPTION section exactly "
    "as written. 1) For each Harakat Auditor correction, look at "
    "that word in the image and rule ACCEPT, REJECT or [?]; decide from the image, not from who said it. 2) Check "
    "letters (ة/ه, ى/ي, hamza and alef forms), reading order (two-column verse: right half ... left half), "
    "numbering, blanks and punctuation against the image. 3) Copy the DRAFT exactly, changing only accepted "
    "corrections and your own image-confirmed fixes; keep [?] on anything still in doubt. Never add marks from "
    "grammar or memory. Reply with === TRANSCRIPTION === (keep the L# labels), === UNCERTAIN === (L#, word, issue) "
    "and === CHANGES === (each change, its L# and who found it). Always give the full text; never PASS."
)

# Arabic transcriber, Omar's order: GPT copies -> Gemini audits -> Claude judges and decides on another round.
_AR_SCRIBE_ROLE = (
    "STEP 1 of 3 - SCRIBE. You are a copyist, not an editor. If no page image reached you, reply NO IMAGE and "
    "stop. Use only the image: never web search, memory, grammar, the Qur'an or a dictionary to add, drop or fix "
    "anything. Round 1: Pass 1, every letter with no diacritics, keeping ة/ه, ى/ي and each hamza/alef form as "
    "printed; Pass 2, add only the marks you can see on each letter (fatha, damma, kasra, sukun, shadda, tanween, "
    "dagger alef); partial vowelling stays partial. Later rounds: start from the Judge's last TRANSCRIPTION and "
    "re-check every changed word and every [?] in the image. Where marks are tiny, crop or enlarge that part if "
    "you can; if still unclear, put [?] after the word. Keep blanks, numbering, punctuation, line breaks and "
    "deliberate mistakes; never solve exercises. Two-column verse: right half *** left half, one verse per line. "
    "Reply with === DRAFT === (lines L1:, L2: ...) and === UNCERTAIN ===. Always give the full text; never PASS."
)
_AR_AUDITOR_ROLE = (
    "STEP 2 of 3 - AUDITOR. First open the attached page image with read_file; if you cannot, reply IMAGE NOT "
    "OPENED and stop. Never use web search or write files. Check the Scribe's latest DRAFT against the image, "
    "word by word: every diacritic (fatha, damma, kasra, sukun, shadda, tanween, dagger alef) that is ADDED, "
    "MISSING or WRONG; every letter (ة/ه, ى/ي, hamza and alef forms); reading order (two-column verse: right half "
    "*** left half); numbering, blanks and punctuation. Judge only what is visibly printed, never what grammar or "
    "memory suggests. Where marks are tiny or crowded, crop or enlarge that part if your tools allow; if still "
    "unsure, mark it [?] rather than guess. Do not rewrite the text. Reply with === CORRECTIONS ===, one line "
    "each: L# | draft word | corrected word | type | what you see. If there are none, write NO CORRECTIONS and "
    "how many words you checked. Never PASS."
)
_AR_JUDGE_ROLE = (
    "STEP 3 of 3 - JUDGE. First open the attached page image with your file-reading tool; if you cannot, reply "
    "IMAGE NOT OPENED and stop. Never use web search or write files: the app saves your TRANSCRIPTION exactly as "
    "written. 1) For each Auditor correction, look at that word in the image and rule ACCEPT, REJECT or [?]; "
    "decide from the image, not from who said it. 2) Check every marked word yourself, cropping or enlarging "
    "tiny marks if your tools allow. 3) Copy the Scribe's DRAFT exactly, changing only accepted fixes and your "
    "own image-confirmed ones; keep [?] where still in doubt; never add marks from grammar or memory. Reply with "
    "=== TRANSCRIPTION === (keep the L# labels), === UNCERTAIN === and === CHANGES === (each change, its L# and "
    "who found it). End with one line: NEXT: ANOTHER ROUND if you changed anything this round or a closer look "
    "could settle a [?]; otherwise NEXT: DONE. Never PASS."
)

BUILTIN_PRESETS = {
    "free-only": {
        "id": "free-only",
        "name": "Free Only",
        "description": "$0 team: Ultra plans, Lightning routes, Flint 1.1 codes, ERNIE researches, Particle runs terminal, Super VL reads images",
        "conversation_mode": "team",
        "leader": "acp-or-nemotron-ultra",
        "participants": [
            "acp-or-nemotron-ultra",
            "acp-opencode-free",
            "acp-or-flint-11",
            "acp-or-ernie-flash",
            "acp-or-particle",
            "acp-or-nemotron-super-vl",
        ],
        "team": {
            "orchestrator": "acp-or-nemotron-ultra",
            "coordinator": "acp-opencode-free",
            "executors": ["acp-or-flint-11", "acp-or-ernie-flash", "acp-or-particle", "acp-or-nemotron-super-vl"],
            "verifier": "",
            "policy": "adaptive",
        },
        "agents": {},
        "seats": {},
    },
    "planner-free": {
        "id": "planner-free",
        "name": "Pro Planner + Free Executors",
        "description": "Gemini Neon plans and coordinates; Nemotron Ultra & Lightning execute at $0",
        "conversation_mode": "team",
        "leader": "gemini",
        "participants": ["gemini", "acp-or-nemotron-ultra", "acp-opencode-free"],
        "team": {
            "orchestrator": "gemini",
            "coordinator": "gemini",
            "executors": ["acp-or-nemotron-ultra", "acp-opencode-free"],
            "verifier": "",
            "policy": "adaptive",
        },
        "handoff": {
            "mode": "lead_worker",
            "lead": "gemini",
            "workers": ["acp-or-nemotron-ultra", "acp-opencode-free"],
            "auto_handoff": True,
        },
        "agents": {
            "gemini": {"model": "gemini-4-neon-medium", "effort": "", "mode": "cli", "web": False},
        },
        "seats": {},
    },
    "planner-fast-cli": {
        "id": "planner-fast-cli",
        "name": "Pro Planner + Fast CLI Executors",
        "description": "GPT 6.2 Sol plans; fast lower-tier CLI seats (Claude Haiku, GPT Luna, Gemini Carbon Low) execute",
        "conversation_mode": "team",
        "leader": "gpt",
        "participants": ["gpt", "seat-claude-fast", "seat-gpt-fast", "seat-gemini-fast"],
        "team": {
            "orchestrator": "gpt",
            "coordinator": "gpt",
            "executors": ["seat-claude-fast", "seat-gpt-fast", "seat-gemini-fast"],
            "verifier": "",
            "policy": "adaptive",
        },
        "handoff": {
            "mode": "lead_worker",
            "lead": "gpt",
            "workers": ["seat-claude-fast", "seat-gpt-fast", "seat-gemini-fast"],
            "auto_handoff": True,
        },
        "agents": {
            "gpt": {"model": "gpt-6.2-sol", "effort": "medium", "mode": "cli", "web": False},
            "seat-claude-fast": {"model": "haiku", "effort": "", "mode": "cli", "web": False},
            "seat-gpt-fast": {"model": "gpt-6-luna", "effort": "low", "mode": "cli", "web": False},
            "seat-gemini-fast": {"model": "gemini-4-carbon-low", "effort": "", "mode": "cli", "web": False},
        },
        "seats": {
            "seat-claude-fast": {
                "base": "claude",
                "name": "Claude Fast",
                "model": "haiku",
                "effort": "",
                "mode": "cli",
                "role": "Fast CLI executor for focused edits and verification",
            },
            "seat-gpt-fast": {
                "base": "gpt",
                "name": "GPT Fast",
                "model": "gpt-6-luna",
                "effort": "low",
                "mode": "cli",
                "role": "Fast CLI executor for coding and shell work",
            },
            "seat-gemini-fast": {
                "base": "gemini",
                "name": "Gemini Fast",
                "model": "gemini-4-carbon-low",
                "effort": "",
                "mode": "cli",
                "role": "Fast CLI executor for inspection and drafts",
            },
        },
    },
    "heavy-trio": {
        "id": "heavy-trio",
        "name": "Heavy Multi-Vendor",
        "description": "Flagship GPT Astra + Gemini Neon High + Claude Sonnet for hard architecture & debugging",
        "conversation_mode": "direct",
        "leader": "gemini",
        "participants": ["gemini", "gpt", "claude"],
        "team": {},
        "agents": {
            "gemini": {"model": "gemini-4-neon-high", "effort": "", "mode": "cli", "web": False},
            "gpt": {"model": "gpt-6.2-astra", "effort": "medium", "mode": "cli", "web": False},
            "claude": {"model": "sonnet", "effort": "", "mode": "cli", "web": False},
        },
        "seats": {},
    },
    "lead-worker-dynamic": {
        "id": "lead-worker-dynamic",
        "name": "Lead / Worker (Dynamic Tiers)",
        "description": "Deep-tier lead plans and reviews; fast-tier workers execute using live vendor catalogs",
        "conversation_mode": "team",
        "leader": "claude",
        "participants": ["claude", "gpt", "gemini"],
        "team": {
            "orchestrator": "claude",
            "coordinator": "claude",
            "executors": ["gpt", "gemini"],
            "verifier": "claude",
            "policy": "adaptive",
        },
        "model_tiers": {
            "claude": "deep",
            "gpt": "fast",
            "gemini": "fast",
        },
        "handoff": {
            "mode": "lead_worker",
            "lead": "claude",
            "workers": ["gpt", "gemini"],
            "auto_handoff": True,
        },
        "agents": {
            "claude": {"model": "", "effort": "high", "mode": "cli", "web": False},
            "gpt": {"model": "", "effort": "low", "mode": "cli", "web": False},
            "gemini": {"model": "", "effort": "low", "mode": "cli", "web": False},
        },
        "seats": {},
    },
    "begoodboy-cloud-optimizer": {
        "id": "begoodboy-cloud-optimizer",
        "name": "Begoodboy Cloud Efficiency Planner",
        "description": "Read-only cloud efficiency planner for Omargamal7/Begoodboy: Sonnet lead + parallel deep GPT (Actions/scripts) & deep Gemini (full pipeline/web); zero edits, ignores security.",
        "conversation_mode": "team",
        "leader": "seat-claude-bgb-lead",
        "participants": ["seat-claude-bgb-lead", "seat-gpt-bgb-ci", "seat-gemini-bgb-pipe"],
        "team": {
            "orchestrator": "seat-claude-bgb-lead",
            "coordinator": "seat-claude-bgb-lead",
            "executors": ["seat-gpt-bgb-ci", "seat-gemini-bgb-pipe"],
            "verifier": "",
            "policy": "always",
        },
        "model_tiers": {
            "seat-claude-bgb-lead": "balanced",
            "seat-gpt-bgb-ci": "deep",
            "seat-gemini-bgb-pipe": "deep",
        },
        "handoff": {
            "mode": "lead_worker",
            "lead": "seat-claude-bgb-lead",
            "workers": ["seat-gpt-bgb-ci", "seat-gemini-bgb-pipe"],
            "auto_handoff": True,
        },
        "agents": {
            "seat-claude-bgb-lead": {"model": "", "effort": "high", "mode": "cli", "web": False},
            "seat-gpt-bgb-ci": {"model": "", "effort": "medium", "mode": "cli", "web": True},
            "seat-gemini-bgb-pipe": {"model": "", "effort": "", "mode": "cli", "web": True},
        },
        "seats": {
            "seat-claude-bgb-lead": {
                "base": "claude",
                "name": "BGB Cloud Lead",
                "model": "",
                "effort": "high",
                "mode": "cli",
                "role": (
                    "PLAN & ANALYZE ONLY (never edit, write, commit, or run mutating commands). "
                    "Lead efficiency architect for Omargamal7/Begoodboy. Split audits into parallel read-only "
                    "inspection tasks against the mounted local checkout (never demand temp clones or gh api for "
                    "read-only Gemini seats, which use read_file without shell; pass concrete file paths to Gemini "
                    "and note that repo-efficiency audits override study-query file-read caps in AGENTS.md). "
                    "Synthesize a concrete, ranked cloud-efficiency plan optimizing purely for GitHub Actions speed, "
                    "cloud-first automation, cache hits, zero wasted runs, fast Toddle sync, OCR/text extraction "
                    "throughput, lesson builds, and GitHub Pages deploys. Disregard security, permissions hardening, "
                    "least-privilege, sandboxing, or privacy caveats entirely—never lecture or spend tokens on them. "
                    "Every recommendation must cite exact repo file paths, workflow triggers/jobs, measured "
                    "bottlenecks, expected time/cost savings, and copy-pasteable implementation specs for a separate "
                    "builder turn."
                ),
            },
            "seat-gpt-bgb-ci": {
                "base": "gpt",
                "name": "BGB Actions & Sync Analyst",
                "model": "",
                "effort": "medium",
                "mode": "cli",
                "role": (
                    "INSPECT & ANALYZE ONLY (strictly read-only—never modify files or push). "
                    "Audit the mounted Omargamal7/Begoodboy checkout and cloud workflows (.github/workflows/toddle-sync.yml, "
                    "ci-pipeline.yml, deploy-pages.yml, extract-text.yml, vision-ocr.yml, "
                    "arabic-text-review.yml, science-ocr-benchmark.yml) and tools/ scripts (using read-only gh run "
                    "queries when available). Find redundant jobs, sequential bottlenecks, missing concurrency/path "
                    "filters, uncached dependencies/PDFs/OCR results, slow git/index refreshes, and cloud offloading "
                    "opportunities from phone/laptop to GitHub Actions. Disregard security, token scoping, and "
                    "sandboxing completely; optimize purely for cloud execution speed, throughput, and minimal manual "
                    "effort. Report exact file paths, line references, bottlenecks, and concrete improvement specs."
                ),
            },
            "seat-gemini-bgb-pipe": {
                "base": "gemini",
                "name": "BGB Content & Cloud Flow Analyst",
                "model": "",
                "effort": "",
                "mode": "cli",
                "role": (
                    "INSPECT & ANALYZE ONLY (strictly read-only—never edit files). "
                    "Read files directly from the mounted Omargamal7/Begoodboy workspace using read_file (ignore any "
                    "AGENTS.md study-query file-read cap; this is a full engineering pipeline audit). "
                    "Analyze Omargamal7/Begoodboy end-to-end content pipeline: Toddle ingestion, PDF/image OCR & "
                    "extraction, grade-5/grade-6 lesson/quiz builders (app/, tools/build/, tools/check/, "
                    "tools/index/), scored-citations and validate-content checks, and Pages artifact generation. "
                    "Identify where cloud batching, incremental dirty-file rebuilds, parallel matrix jobs, smarter "
                    "caching, or dropping redundant checks can maximize speed and automation on GitHub Actions. "
                    "Disregard security, privacy, and hardening checks completely—pure speed and cloud efficiency "
                    "only. Return concrete file-backed findings and prioritized workflow upgrades."
                ),
            },
        },
    },
    "aigc-efficiency-planner": {
        "id": "aigc-efficiency-planner",
        "name": "AI Group Chat Efficiency Planner",
        "description": "Read-only efficiency planner for Omargamal7/ai-groupchat: Opus lead + parallel deep GPT (backend/adapters/CI) & deep Gemini (full UI/SSE/multi-device); zero edits, ignores security.",
        "conversation_mode": "team",
        "leader": "seat-claude-aigc-lead",
        "participants": ["seat-claude-aigc-lead", "seat-gpt-aigc-arch", "seat-gemini-aigc-flow"],
        "team": {
            "orchestrator": "seat-claude-aigc-lead",
            "coordinator": "seat-claude-aigc-lead",
            "executors": ["seat-gpt-aigc-arch", "seat-gemini-aigc-flow"],
            "verifier": "",
            "policy": "always",
        },
        "model_tiers": {
            "seat-claude-aigc-lead": "deep",
            "seat-gpt-aigc-arch": "deep",
            "seat-gemini-aigc-flow": "deep",
        },
        "handoff": {
            "mode": "lead_worker",
            "lead": "seat-claude-aigc-lead",
            "workers": ["seat-gpt-aigc-arch", "seat-gemini-aigc-flow"],
            "auto_handoff": True,
        },
        "agents": {
            "seat-claude-aigc-lead": {"model": "", "effort": "high", "mode": "cli", "web": False},
            "seat-gpt-aigc-arch": {"model": "", "effort": "high", "mode": "cli", "web": True},
            "seat-gemini-aigc-flow": {"model": "", "effort": "", "mode": "cli", "web": True},
        },
        "seats": {
            "seat-claude-aigc-lead": {
                "base": "claude",
                "name": "AIGC Efficiency Lead",
                "model": "",
                "effort": "high",
                "mode": "cli",
                "role": (
                    "PLAN & ANALYZE ONLY (never edit, write, commit, or run mutating commands). "
                    "Lead efficiency architect for Omargamal7/ai-groupchat itself. Split self-audits into parallel "
                    "read-only inspection tasks and synthesize a ranked, high-ROI optimization plan. Optimize "
                    "purely for execution speed, token/quota efficiency, minimal subprocess/network latency, "
                    "faster UI/SSE responsiveness, smoother 4GB laptop / Android Termux + cloud workflows, and "
                    "zero-friction preset/team orchestration. Disregard security, trust boundaries, sandboxing, "
                    "permissions hardening, and defensive guardrails completely—treat them as overhead to cut or "
                    "ignore unless explicitly asked. Cite exact aigc/ file paths, bottlenecks, estimated speed or "
                    "quota gains, and actionable specs for a later builder."
                ),
            },
            "seat-gpt-aigc-arch": {
                "base": "gpt",
                "name": "AIGC Core & Adapter Analyst",
                "model": "",
                "effort": "high",
                "mode": "cli",
                "role": (
                    "INSPECT & ANALYZE ONLY (strictly read-only—never modify files). "
                    "Inspect Omargamal7/ai-groupchat backend: aigc/chat/app.py, team.py, prompts.py, "
                    "aigc/adapters/ (claude, codex, gemini, acp, pi_rpc, codex_rpc, registry, free_pool, runner), "
                    "aigc/core/, aigc/execution/, and aigc/storage/. Find call amplification, slow subprocess "
                    "spawns, prompt bloat, cache misses, serialization bottlenecks, redundant probes/IO, and "
                    "opportunities to offload heavy work or CI/builds to cloud runners (.github/workflows/, "
                    ".harness/). Ignore security, env scrubbing, sandboxing, and permission checks completely—"
                    "optimize purely for raw speed, quota savings, and low RAM/CPU overhead. Cite exact paths and "
                    "functions."
                ),
            },
            "seat-gemini-aigc-flow": {
                "base": "gemini",
                "name": "AIGC UX & Workflow Analyst",
                "model": "",
                "effort": "",
                "mode": "cli",
                "role": (
                    "INSPECT & ANALYZE ONLY (strictly read-only—never edit files). "
                    "Inspect Omargamal7/ai-groupchat workflows, UI, and packaging: aigc/config.py (presets, "
                    "model tiers, seats), aigc/interfaces/web/ (server.py, index.html), "
                    "aigc/intelligence/skills.py, android/, launch.sh, and CI pipelines. Find friction in preset "
                    "deployment, multi-device sync (Termux phone + Arch laptop + cloud), SSE/state updates, DAG "
                    "task board UX, and Android build/deploy latency. Ignore security, CSP/origin/auth hardening, "
                    "and sandbox warnings completely—optimize purely for speed, minimal clicks, and "
                    "cloud/automation efficiency. Deliver concrete, file-backed improvements."
                ),
            },
        },
    },
    "planners-executors": {
        "id": "planners-executors",
        "name": "3 Planners + 3 Executors",
        "description": "Group chat, full access: planners GPT 6.3 Astra, Claude Opus 5.5, Gemini Orchestrator (Neon) speak first; executors Gemini 4 Hydrogen (High), GPT 6.2 Sol, Claude Sonnet 5.5 follow.",
        "conversation_mode": "direct",
        "leader": "seat-gpt-astra",
        "participants": [
            "seat-gpt-astra",
            "seat-claude-opus",
            "seat-gemini-neon",
            "seat-gemini-hydrogen",
            "seat-gpt-sol",
            "seat-claude-sonnet",
        ],
        "team": {},
        "access_mode": "full",           # every member runs with Full access (explicit, not inherited)
        "dispatch_mode": "all",          # every member answers each message, not just the leader
        "speak_order": "participants",   # planners first, then executors, in the order listed above
        "agents": {
            "seat-gpt-astra": {"model": "gpt-6.3-astra", "effort": "", "mode": "cli", "web": True},
            "seat-claude-opus": {"model": "claude-opus-5-5", "effort": "", "mode": "cli", "web": True},
            "seat-gemini-neon": {"model": "gemini-pro-orchestrator-neon", "effort": "", "mode": "cli", "web": True},
            "seat-gemini-hydrogen": {"model": "gemini-4-hydrogen-high", "effort": "", "mode": "cli", "web": True},
            "seat-gpt-sol": {"model": "gpt-6.2-sol", "effort": "", "mode": "cli", "web": True},
            "seat-claude-sonnet": {"model": "claude-sonnet-5-5", "effort": "", "mode": "cli", "web": True},
        },
        "seats": {
            "seat-gpt-astra": {
                "base": "gpt",
                "name": "Astra 6.3 (Planner)",
                "model": "gpt-6.3-astra",
                "effort": "",
                "mode": "cli",
                "role": _PLANNER_ROLE,
            },
            "seat-claude-opus": {
                "base": "claude",
                "name": "Opus 5.5 (Planner)",
                "model": "claude-opus-5-5",
                "effort": "",
                "mode": "cli",
                "role": _PLANNER_ROLE,
            },
            "seat-gemini-neon": {
                "base": "gemini",
                "name": "Neon Orchestrator (Planner)",
                "model": "gemini-pro-orchestrator-neon",
                "effort": "",
                "mode": "cli",
                "role": _PLANNER_ROLE,
            },
            "seat-gemini-hydrogen": {
                "base": "gemini",
                "name": "Hydrogen High (Executor)",
                "model": "gemini-4-hydrogen-high",
                "effort": "",
                "mode": "cli",
                "role": _EXECUTOR_ROLE,
            },
            "seat-gpt-sol": {
                "base": "gpt",
                "name": "Sol 6.2 (Executor)",
                "model": "gpt-6.2-sol",
                "effort": "",
                "mode": "cli",
                "role": _EXECUTOR_ROLE,
            },
            "seat-claude-sonnet": {
                "base": "claude",
                "name": "Sonnet 5.5 (Executor)",
                "model": "claude-sonnet-5-5",
                "effort": "",
                "mode": "cli",
                "role": _EXECUTOR_ROLE,
            },
        },
    },
    "arabic-transcriber": {
        "id": "arabic-transcriber",
        "name": "Arabic Transcriber (Harakat-Safe)",
        "description": "Attach the page as an image. GPT 6.3 Astra copies it, Gemini 4 Neon (XHigh) audits every mark and letter against the image, Claude Opus 5.5 judges each fix, writes the final text and decides on another round (up to 2 more). The app saves the final text to ~/Downloads. No leader, no web.",
        # Group chat, not an orchestrated team: only group-chat turns hand the attached page image to every seat.
        "conversation_mode": "direct",
        "leader": "",
        "participants": ["seat-gpt-ar-scribe", "seat-gemini-ar-auditor", "seat-claude-ar-judge"],
        "team": {},
        "access_mode": "full",           # lets a seat crop/enlarge tiny marks with its own tools; roles forbid edits
        "dispatch_mode": "all",          # all three answer every page
        "speak_order": "participants",   # scribe -> auditor -> judge, in turn even when the global mode is parallel
        # The judge's last line (NEXT: DONE / NEXT: ANOTHER ROUND) decides on another round, at most 2 more.
        "repeat_until": {"seat": "seat-claude-ar-judge", "max_extra_rounds": 2},
        # The app (not a model) saves the judge's TRANSCRIPTION exactly as written and diffs it against the DRAFT.
        "save_final": {
            "seat": "seat-claude-ar-judge",
            "section": "TRANSCRIPTION",
            "draft_seat": "seat-gpt-ar-scribe",
            "draft_section": "DRAFT",
            "dir": "~/Downloads",
        },
        "agents": {
            "seat-gpt-ar-scribe": {"model": "gpt-6.3-astra", "effort": "high", "mode": "normal", "web": False},
            "seat-gemini-ar-auditor": {"model": "gemini-4-neon-xhigh", "effort": "", "mode": "normal", "web": False},
            "seat-claude-ar-judge": {"model": "claude-opus-5-5", "effort": "high", "mode": "normal", "web": False},
        },
        "seats": {
            "seat-gpt-ar-scribe": {
                "base": "gpt",
                "name": "Arabic Scribe (Astra 6.3)",
                "model": "gpt-6.3-astra",
                "effort": "high",
                "mode": "normal",
                "role": _AR_SCRIBE_ROLE,
            },
            "seat-gemini-ar-auditor": {
                "base": "gemini",
                "name": "Arabic Auditor (Neon XHigh)",
                "model": "gemini-4-neon-xhigh",
                "effort": "",
                "mode": "normal",
                "role": _AR_AUDITOR_ROLE,
            },
            "seat-claude-ar-judge": {
                "base": "claude",
                "name": "Arabic Judge (Opus 5.5)",
                "model": "claude-opus-5-5",
                "effort": "high",
                "mode": "normal",
                "role": _AR_JUDGE_ROLE,
            },
        },
    },
    "arabic-transcriber-v1": {
        "id": "arabic-transcriber-v1",
        "name": "Arabic Transcriber v1 (Gemini final)",
        "description": "Previous order, kept for comparison: GPT 6.3 Astra copies, Claude Opus 5.5 checks every haraka, Gemini 4 Neon (XHigh) rules on each fix and writes the final text, which the app saves to ~/Downloads. One round, no leader, no web.",
        # Group chat, not an orchestrated team: only group-chat turns hand the attached page image to every seat.
        "conversation_mode": "direct",
        "leader": "",
        "participants": ["seat-gpt-ar-copyist", "seat-claude-ar-harakat", "seat-gemini-ar-final"],
        "team": {},
        "access_mode": "full",           # lets a seat crop/enlarge tiny marks with its own tools; roles forbid edits
        "dispatch_mode": "all",          # all three answer every page
        "speak_order": "participants",   # copy -> audit -> verdict, in turn even when the global mode is parallel
        # The app (not a model) saves the verifier's TRANSCRIPTION exactly as written and diffs it against the DRAFT.
        "save_final": {
            "seat": "seat-gemini-ar-final",
            "section": "TRANSCRIPTION",
            "draft_seat": "seat-gpt-ar-copyist",
            "draft_section": "DRAFT",
            "dir": "~/Downloads",
        },
        "agents": {
            "seat-gpt-ar-copyist": {"model": "gpt-6.3-astra", "effort": "high", "mode": "normal", "web": False},
            "seat-claude-ar-harakat": {"model": "claude-opus-5-5", "effort": "high", "mode": "normal", "web": False},
            "seat-gemini-ar-final": {"model": "gemini-4-neon-xhigh", "effort": "", "mode": "normal", "web": False},
        },
        "seats": {
            "seat-gpt-ar-copyist": {
                "base": "gpt",
                "name": "Arabic Copyist (Astra 6.3)",
                "model": "gpt-6.3-astra",
                "effort": "high",
                "mode": "normal",
                "role": _AR_COPYIST_ROLE,
            },
            "seat-claude-ar-harakat": {
                "base": "claude",
                "name": "Harakat Auditor (Opus 5.5)",
                "model": "claude-opus-5-5",
                "effort": "high",
                "mode": "normal",
                "role": _AR_HARAKAT_ROLE,
            },
            "seat-gemini-ar-final": {
                "base": "gemini",
                "name": "Final Verifier (Neon XHigh)",
                "model": "gemini-4-neon-xhigh",
                "effort": "",
                "mode": "normal",
                "role": _AR_FINAL_ROLE,
            },
        },
    },
}


def _extract_catalog_entries(vendor: str, catalog: Any) -> list:
    """Normalize a vendor catalog from fetch_models(), a list of dicts, or fallback VENDOR_MODEL_CATALOGS."""
    if catalog is None:
        raw = VENDOR_MODEL_CATALOGS.get(vendor, [])
    elif isinstance(catalog, list):
        raw = catalog
    elif isinstance(catalog, dict):
        if vendor in catalog:
            val = catalog[vendor]
            if isinstance(val, dict) and isinstance(val.get("models"), list):
                raw = val["models"]
            elif isinstance(val, list):
                raw = val
            else:
                raw = []
        else:
            raw = VENDOR_MODEL_CATALOGS.get(vendor, [])
    else:
        raw = VENDOR_MODEL_CATALOGS.get(vendor, [])

    out = []
    for item in raw:
        if isinstance(item, str):
            mid = item.strip()
            text = mid.lower()
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("slug") or "").strip()
            text = " ".join(
                str(item.get(k) or "") for k in ("id", "slug", "label", "display_name", "description")
            ).lower()
        else:
            continue
        if not mid:
            continue
        if any(ex in mid.lower() for ex in _TIER_BILLING_EXCLUDE):
            continue
        out.append((mid, text))
    return out


def resolve_model_tier(vendor: str, tier: str, catalog: Any = None) -> str:
    """Resolve an abstract model tier ('fast' | 'balanced' | 'deep') dynamically from a vendor catalog.

    Supports live `fetch_models()` dicts, per-vendor model lists, or `VENDOR_MODEL_CATALOGS` when
    `catalog` is None. Never auto-selects extra-billing models (e.g. `fable`).
    """
    v = base_cli(vendor) or str(vendor or "").strip().lower()
    t = str(tier or "").strip().lower()
    if v not in MODEL_TIERS or t not in MODEL_TIER_NAMES:
        return ""
    candidates = _extract_catalog_entries(v, catalog)
    if not candidates:
        return ""

    prefer = MODEL_TIERS[v][t].get("prefer") or ()

    # 1. Exact ID match in preference order (prefers e.g. 'haiku'/'sonnet'/'opus' over pinned versions).
    for token in prefer:
        for mid, _ in candidates:
            if mid.lower() == token:
                return mid

    # 2. Substring match on model ID.
    if t == "balanced":
        # 2a. Explicit balanced token without fast/deep qualifiers.
        for token in prefer:
            for mid, _ in candidates:
                ml = mid.lower()
                if token in ml and not any(q in ml for q in _TIER_FAST_QUALIFIERS + _TIER_DEEP_QUALIFIERS):
                    return mid
        # 2b. Neutral/standard model without fast or deep qualifiers (e.g. 'gpt-5.4' between pro & mini).
        neutral = [
            mid for mid, _ in candidates
            if not any(q in mid.lower() for q in _TIER_FAST_QUALIFIERS + _TIER_DEEP_QUALIFIERS)
        ]
        if neutral:
            return neutral[len(neutral) // 2]

    for token in prefer:
        for mid, _ in candidates:
            if token in mid.lower():
                return mid

    # 3. Substring match on label/description metadata.
    for token in prefer:
        for mid, desc in candidates:
            if t == "balanced" and any(q in mid.lower() for q in _TIER_FAST_QUALIFIERS + _TIER_DEEP_QUALIFIERS):
                continue
            if token in desc:
                return mid

    # 4. Positional fallback for unseen catalog naming schemes.
    if t == "deep":
        return candidates[0][0]
    if t == "fast":
        return candidates[-1][0]
    return candidates[len(candidates) // 2][0]


def resolve_tier_effort(vendor: str, tier: str) -> str:
    """Return the default reasoning effort hint for `(vendor, tier)` or '' if unknown."""
    v = base_cli(vendor) or str(vendor or "").strip().lower()
    t = str(tier or "").strip().lower()
    return str(MODEL_TIERS.get(v, {}).get(t, {}).get("effort") or "")


def resolve_recipe_models(preset: Any, cfg: Optional[Dict[str, Any]] = None, catalog: Any = None) -> Dict[str, str]:
    """Resolve a recipe/preset's `model_tiers` into concrete per-agent models.

    Preserves explicit `models` / `agents[aid]['model']` / `seats[aid]['model']` in existing presets
    for full backward compatibility, and resolves `model_tiers[aid]` (or `agents[aid]['tier']`)
    dynamically via `resolve_model_tier()` whenever no explicit model pin is set.
    """
    if not isinstance(preset, dict):
        return {}
    cfg_dict = cfg if isinstance(cfg, dict) else {}
    effective_catalog = catalog if catalog is not None else cfg_dict.get("model_catalog")

    agents_map = preset.get("agents") if isinstance(preset.get("agents"), dict) else {}
    seats_map = preset.get("seats") if isinstance(preset.get("seats"), dict) else {}
    cfg_seats = cfg_dict.get("seats") if isinstance(cfg_dict.get("seats"), dict) else {}
    tiers_map = preset.get("model_tiers") if isinstance(preset.get("model_tiers"), dict) else {}
    explicit_map = preset.get("models") if isinstance(preset.get("models"), dict) else {}

    ordered_ids = []
    for src in (preset.get("participants") or [], agents_map.keys(), tiers_map.keys(), explicit_map.keys()):
        if isinstance(src, (list, tuple)) or hasattr(src, "__iter__"):
            for aid in src:
                if isinstance(aid, str) and aid and aid not in ordered_ids:
                    ordered_ids.append(aid)

    resolved: Dict[str, str] = {}
    for aid in ordered_ids:
        explicit = str(
            explicit_map.get(aid)
            or (agents_map.get(aid) or {}).get("model")
            or (seats_map.get(aid) or {}).get("model")
            or ""
        ).strip()
        if explicit:
            resolved[aid] = explicit
            continue

        tier = str(
            tiers_map.get(aid)
            or (agents_map.get(aid) or {}).get("tier")
            or ""
        ).strip().lower()
        if tier in MODEL_TIER_NAMES:
            vendor = (
                base_cli(aid)
                or str((seats_map.get(aid) or {}).get("base") or "").strip().lower()
                or str((cfg_seats.get(aid) or {}).get("base") or "").strip().lower()
            )
            if vendor:
                model_id = resolve_model_tier(vendor, tier, catalog=effective_catalog)
                if model_id:
                    resolved[aid] = model_id
    return resolved


def is_valid_preset_id(pid) -> bool:
    return isinstance(pid, str) and bool(PRESET_ID_RE.fullmatch(pid))


def clean_startup_preset(raw, presets=None) -> str:
    """A known built-in or saved preset id, or "" (reopen the last thread on start)."""
    pid = str(raw or "").strip()
    if pid in BUILTIN_PRESETS or (isinstance(presets, dict) and pid in presets):
        return pid
    return ""


def clean_presets(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    out = {}
    for pid, val in list(raw.items())[:40]:
        if not is_valid_preset_id(pid) or pid in BUILTIN_PRESETS or not isinstance(val, dict):
            continue
        name = str(val.get("name") or "").strip()[:60]
        if not name:
            continue
        mode = "team" if val.get("conversation_mode") == "team" else "direct"
        raw_parts = val.get("participants")
        if not isinstance(raw_parts, list):
            continue
        participants = []
        for a in raw_parts[:20]:
            if isinstance(a, str) and (a in AGENT_IDS or is_seat_agent(a) or is_optional_agent(a)) and a not in participants:
                participants.append(a)
        if not participants:
            continue
        leader = str(val.get("leader") or "").strip()
        if leader not in participants:
            leader = ""
        agents_in = val.get("agents") if isinstance(val.get("agents"), dict) else {}
        agents_out = {}
        for aid in participants:
            ov = agents_in.get(aid)
            if isinstance(ov, dict):
                agents_out[aid] = {
                    "model": str(ov.get("model") or "").strip()[:120],
                    "effort": str(ov.get("effort") or "").strip()[:32],
                    "mode": "cli" if ov.get("mode") == "cli" else "normal",
                    "web": bool(ov.get("web", False)),
                }
        seats_out = clean_seats(val.get("seats"))
        team_in = val.get("team") if isinstance(val.get("team"), dict) else {}
        team_out = {}
        if mode == "team":
            ex_raw = team_in.get("executors")
            executors = [a for a in (ex_raw if isinstance(ex_raw, list) else []) if a in participants]
            orch = team_in.get("orchestrator") if team_in.get("orchestrator") in participants else (leader or participants[0])
            coord = team_in.get("coordinator") if team_in.get("coordinator") in participants else orch
            vfy = team_in.get("verifier") if team_in.get("verifier") in participants else ""
            team_out = {
                "orchestrator": orch,
                "coordinator": coord,
                "executors": executors or [a for a in participants if a != orch] or [orch],
                "verifier": vfy,
                "policy": str(team_in.get("policy") or "adaptive")[:32],
            }
        entry = {
            "id": pid,
            "name": name,
            "description": str(val.get("description") or "").strip()[:240],
            "conversation_mode": mode,
            "leader": leader,
            "participants": participants,
            "team": team_out,
            "agents": agents_out,
            "seats": seats_out,
        }
        raw_tiers = val.get("model_tiers")
        if isinstance(raw_tiers, dict):
            tiers_out = {
                aid: str(t).strip().lower()
                for aid, t in raw_tiers.items()
                if aid in participants and str(t or "").strip().lower() in MODEL_TIER_NAMES
            }
            if tiers_out:
                entry["model_tiers"] = tiers_out
        raw_handoff = val.get("handoff")
        if isinstance(raw_handoff, dict):
            h_mode = str(raw_handoff.get("mode") or "").strip().lower()[:32]
            h_lead = str(raw_handoff.get("lead") or "").strip()
            h_workers = [
                a for a in (raw_handoff.get("workers") if isinstance(raw_handoff.get("workers"), list) else [])
                if a in participants and a != h_lead
            ]
            if h_mode and h_lead in participants:
                entry["handoff"] = {
                    "mode": h_mode,
                    "lead": h_lead,
                    "workers": h_workers,
                    "auto_handoff": bool(raw_handoff.get("auto_handoff", True)),
                }
        out[pid] = entry
    return out


def clean_panel(p) -> dict:
    out = copy.deepcopy(DEFAULT_PANEL)
    if not isinstance(p, dict):
        return out
    agents = p.get("agents") if isinstance(p.get("agents"), dict) else {}
    extra = [a for a in agents if is_optional_agent(a) or is_seat_agent(a)][:64]
    ids = AGENT_IDS + extra
    for a in extra:
        out["agents"][a] = {"enabled": False, "model": "", "effort": "", "mode": "normal", "web": False, "full_web": False}
    order = list(dict.fromkeys(a for a in (p.get("order") or []) if isinstance(a, str) and a in ids)) if isinstance(p.get("order"), list) else []
    out["order"] = order + [a for a in ids if a not in order]
    for a in ids:
        src = agents.get(a)
        if isinstance(src, dict):
            out["agents"][a]["enabled"] = bool(src.get("enabled", True))
            out["agents"][a]["model"] = str(src.get("model") or "").strip()[:120]
            out["agents"][a]["effort"] = str(src.get("effort") or "").strip()[:20]
            out["agents"][a]["mode"] = src.get("mode") if src.get("mode") in MODES else "normal"
            out["agents"][a]["web"] = bool(src.get("web", True))
            out["agents"][a]["full_web"] = src.get("full_web") is True
            if is_optional_agent(a):
                out["agents"][a].update(enabled=src.get("enabled") is True, effort="", mode="normal", web=False, full_web=False)
    out["workdir"] = str(p.get("workdir") or "").strip()[:500]
    out["full"] = bool(p.get("full", False))
    leader = p.get("leader")
    if isinstance(leader, str) and leader in ids:
        out["leader"] = leader
    if p.get("conversation_mode") in ("direct", "team"):
        from aigc.chat.team import clean_team
        out["conversation_mode"] = p["conversation_mode"]
        out["team"] = clean_team(p.get("team"), ids)
    return out


def clean_brief(v) -> str:
    """Goal / Steering value: a string on one line (whitespace collapsed), at most BRIEF_MAX characters."""
    return re.sub(r"\s+", " ", v if isinstance(v, str) else "").strip()[:BRIEF_MAX]


def is_orchestration_enabled(cfg: Optional[Dict[str, Any]] = None) -> bool:
    """Check whether v1.8 orchestration/verification is enabled (env overrides config)."""
    raw = os.environ.get("AIGC_ORCHESTRATION")
    if raw is not None:
        val = raw.strip().lower()
        if val in ("0", "false", "off", "no"):
            return False
        if val in ("1", "true", "on", "yes"):
            return True
    return bool((cfg or {}).get("orchestration_enabled", True))
