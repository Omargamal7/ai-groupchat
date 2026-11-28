"""Blind A/B test tally and label formatting."""

import json

from aigc import config


def setting_label(v):
    return f"{v.get('model') or 'default model'} · {v.get('effort') or 'default effort'}"


def blindtest_stats():
    """Tally of blind A/B votes, grouped by AI and the pair of settings compared."""
    try:
        rows = json.loads(config.BLINDTESTS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        rows = []
    groups = {}
    for r in rows if isinstance(rows, list) else []:
        vs = r.get("variants") or []
        if len(vs) != 2:
            continue
        labels = [setting_label(v) for v in vs]
        if labels[0] == labels[1]:
            continue
        key = (r.get("aid"), tuple(sorted(labels)))
        g = groups.setdefault(key, {"aid": r.get("aid"), "settings": sorted(labels),
                                    "wins": {lb: 0 for lb in labels}, "ties": 0, "tests": 0})
        g["tests"] += 1
        w = r.get("winner")
        if w == "tie":
            g["ties"] += 1
        elif isinstance(w, int) and 0 <= w < 2:
            g["wins"][labels[w]] += 1
    return sorted(groups.values(), key=lambda g: -g["tests"])
