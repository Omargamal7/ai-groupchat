"""Runner registry and provider model catalogs."""

import json
import re
import subprocess

from aigc import config
from aigc.adapters.claude import run_claude
from aigc.adapters.codex import run_gpt
from aigc.adapters.gemini import run_gemini
from aigc.adapters.runner import quick_run, resolve_bin, tail

RUNNERS = {"gpt": run_gpt, "gemini": run_gemini, "claude": run_claude}


def parse_model_list(raw_text):
    """Parse `agy models --output-format json|stream-json`; tolerant of the exact shape."""
    items = None
    try:
        data = json.loads(raw_text)
        items = data
        if isinstance(data, dict):
            for k in ("models", "data", "items", "result"):
                if isinstance(data.get(k), list):
                    items = data[k]
                    break
    except ValueError:
        items = []
        for line in raw_text.splitlines():
            try:
                items.append(json.loads(line))
            except ValueError:
                continue
    out = []
    for it in items if isinstance(items, list) else []:
        if isinstance(it, str):
            out.append({"id": it, "label": it, "description": ""})
        elif isinstance(it, dict):
            mid = it.get("slug") or it.get("id") or it.get("model") or it.get("name")
            if mid:
                label = it.get("display_name") or it.get("displayName") or it.get("label") or it.get("name") or mid
                out.append({"id": str(mid), "label": str(label), "description": str(it.get("description") or "")})
    return out


def fetch_models(cfg):
    cat = {}
    # GPT: the Codex CLI's own catalog
    b = resolve_bin("gpt", cfg)
    entry = {"models": [], "efforts": config.EFFORTS["gpt"], "source": "", "error": ""}
    if b:
        try:
            r = quick_run("gpt", [b, "debug", "models"], timeout=60)
            d = json.loads(r.stdout)
            rows = [m for m in d.get("models", []) if isinstance(m, dict) and m.get("visibility", "list") == "list"]
            rows.sort(key=lambda m: m.get("priority", 999))
            for m in rows:
                entry["models"].append({
                    "id": m.get("slug"), "label": m.get("display_name") or m.get("slug"),
                    "description": m.get("description") or "",
                    "efforts": [x.get("effort") for x in m.get("supported_reasoning_levels", []) if x.get("effort")],
                    "default_effort": m.get("default_reasoning_level") or "",
                })
            entry["source"] = "codex debug models"
        except (OSError, ValueError, subprocess.TimeoutExpired, AttributeError) as e:
            entry["error"] = f"could not read model list: {e}"
    else:
        entry["error"] = "codex not found"
    cat["gpt"] = entry
    # Gemini: Antigravity CLI's `agy models`
    b = resolve_bin("gemini", cfg)
    entry = {"models": [], "efforts": config.EFFORTS["gemini"], "source": "", "error": ""}
    if b:
        try:
            r = quick_run("gemini", [b, "models", "--output-format", "json"], timeout=60)
            entry["models"] = parse_model_list(r.stdout)
            if not entry["models"]:
                # older agy builds: plain "slug<TAB>Display name" lines
                r = quick_run("gemini", [b, "models"], timeout=60)
                for line in r.stdout.splitlines():
                    parts = line.split("\t")
                    if len(parts) >= 2 and re.fullmatch(r"[\w.\-]+", parts[0].strip()):
                        entry["models"].append({"id": parts[0].strip(), "label": parts[1].strip(), "description": ""})
            entry["source"] = "agy models"
            if not entry["models"]:
                entry["error"] = tail(r.stderr) or "agy models returned nothing (sign in first?)"
        except (OSError, subprocess.TimeoutExpired) as e:
            entry["error"] = f"could not read model list: {e}"
    else:
        entry["error"] = "agy not found"
    cat["gemini"] = entry
    # Claude: documented aliases + pinned full names (no list command exists)
    cat["claude"] = {"models": config.CLAUDE_MODELS, "efforts": config.EFFORTS["claude"], "source": "Claude Code docs (aliases)", "error": ""}
    return cat
