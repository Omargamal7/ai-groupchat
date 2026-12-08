"""Explicit OpenRouter free-model pricing gate, using an unauthenticated catalog."""
import json
import re
import threading
import time
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Dict, FrozenSet, Optional, Set, Tuple
from aigc.core.budget import Blocked

URL = "https://openrouter.ai/api/v1/models"
FREE_ID = re.compile(r"openrouter/[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+:free\Z")
DEEPSEEK_ID = re.compile(r"deepseek/[a-zA-Z0-9_.-]+\Z")
CATALOG_TTL_SEC = 300.0
COOLDOWN_SEC = 60.0
LOCK = threading.Lock()
_cooldowns: Dict[str, float] = {}
cooldown = 0.0  # Legacy global fallback when record_failure(error) is called without a model.
_catalog_cache: Optional[Tuple[float, FrozenSet[str]]] = None


def clear_cache() -> None:
    """Clear cached OpenRouter free-model catalog."""
    global _catalog_cache
    with LOCK:
        _catalog_cache = None


def clear_cooldowns() -> None:
    """Clear all per-model and legacy global cooldown timers."""
    global cooldown
    with LOCK:
        _cooldowns.clear()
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


def fetch_free_ids(force_refresh: bool = False) -> Set[str]:
    """Public catalog cached for CATALOG_TTL_SEC; no account or inference request."""
    global _catalog_cache
    if not force_refresh:
        now = time.monotonic()
        with LOCK:
            if _catalog_cache is not None and (now - _catalog_cache[0]) < CATALOG_TTL_SEC:
                return set(_catalog_cache[1])
    try:
        request = urllib.request.Request(URL, headers={"Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=8) as response:
            if response.geturl() != URL:
                raise ValueError("unexpected catalog redirect")
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("catalog too large")
        rows = json.loads(raw).get("data", [])
        if not isinstance(rows, list):
            raise ValueError("invalid catalog")
        ids = frozenset(
            "openrouter/" + row["id"]
            for row in rows
            if isinstance(row, dict)
            and isinstance(row.get("id"), str)
            and valid_id("openrouter/" + row["id"])
            and is_free_row(row, row["id"])
        )
    except (OSError, ValueError, AttributeError) as exc:
        raise Blocked("Free-model catalog unavailable; no inference or fallback.") from exc
    with LOCK:
        _catalog_cache = (time.monotonic(), ids)
    return set(ids)


def is_cooling_down(model: Optional[str] = None) -> bool:
    """Return True if the given free model (or legacy global fallback) is cooling down."""
    now = time.monotonic()
    with LOCK:
        if now < cooldown:
            return True
        if isinstance(model, str) and model.strip():
            return now < _cooldowns.get(model.strip(), 0.0)
        return False


def check_free_model(model):
    if not valid_id(model):
        raise Blocked("An exact OpenRouter :free model ID is required.")
    if is_cooling_down(model):
        raise Blocked("Free pool cooling down after quota error; no fallback.")
    if model not in fetch_free_ids():
        raise Blocked("Selected model is not currently advertised at zero price; no fallback.")


def record_failure(error, model: Optional[str] = None):
    global cooldown
    if re.search(r"\b429\b|rate.limit|quota|too many requests", str(error), re.I):
        now = time.monotonic()
        until = now + COOLDOWN_SEC
        with LOCK:
            expired = [k for k, ts in _cooldowns.items() if ts <= now]
            for k in expired:
                _cooldowns.pop(k, None)
            if isinstance(model, str) and model.strip():
                key = model.strip()
                _cooldowns[key] = max(_cooldowns.get(key, 0.0), until)
            else:
                cooldown = max(cooldown, until)
