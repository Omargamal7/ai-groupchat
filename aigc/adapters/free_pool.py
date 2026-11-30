"""Explicit OpenRouter free-model pricing gate, using an unauthenticated catalog."""
import json
import re
import threading
import time
import urllib.request
from decimal import Decimal, InvalidOperation
from aigc.core.budget import Blocked

URL = "https://openrouter.ai/api/v1/models"
FREE_ID = re.compile(r"openrouter/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+:free\Z")
DEEPSEEK_ID = re.compile(r"deepseek/[a-zA-Z0-9_.-]+\Z")
LOCK = threading.Lock()
cooldown = 0.0

def valid_id(model):
    return isinstance(model, str) and bool(FREE_ID.fullmatch(model))

def valid_deepseek(model):
    return isinstance(model, str) and bool(DEEPSEEK_ID.fullmatch(model))

def is_free_row(row, exact_id):
    if not isinstance(row, dict) or row.get("id") != exact_id:
        return False
    pricing = row.get("pricing")
    if not isinstance(pricing, dict) or not {"prompt", "completion"} <= pricing.keys():
        return False
    try:
        return all(Decimal(str(v)) == 0 for v in pricing.values())
    except (InvalidOperation, ValueError, TypeError):
        return False

def fetch_free_ids():
    """Fresh public catalog; no account or inference request."""
    try:
        request = urllib.request.Request(URL, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=8) as response:
            if response.geturl() != URL:
                raise ValueError("unexpected catalog redirect")
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("catalog too large")
        rows = json.loads(raw).get("data", [])
        if not isinstance(rows,list):
            raise ValueError("invalid catalog")
        return {"openrouter/"+row["id"] for row in rows if isinstance(row,dict)
                and isinstance(row.get("id"),str) and valid_id("openrouter/"+row["id"])
                and is_free_row(row,row["id"])}
    except (OSError, ValueError, AttributeError) as exc:
        raise Blocked("Free-model catalog unavailable; no inference or fallback.") from exc

def check_free_model(model):
    if not valid_id(model):
        raise Blocked("An exact OpenRouter :free model ID is required.")
    with LOCK:
        if time.monotonic() < cooldown:
            raise Blocked("Free pool cooling down after quota error; no fallback.")
    if model not in fetch_free_ids():
        raise Blocked("Selected model is not currently advertised at zero price; no fallback.")

def record_failure(error):
    global cooldown
    if re.search(r"\b429\b|rate.limit|quota|too many requests", str(error), re.I):
        with LOCK:
            cooldown = max(cooldown, time.monotonic() + 60)
