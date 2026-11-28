"""Strict structured verdict schema and parser."""

import json
from typing import Any, Dict, FrozenSet, List

from aigc.core.contracts import ReviewVerdict


VERDICTS: FrozenSet[str] = frozenset(("approve", "request_changes", "escalate"))
_REQUIRED_KEYS = frozenset(
    ("schema_version", "artifact_manifest_sha256", "verdict", "findings", "checks")
)
_FINDING_KEYS = frozenset(("severity", "location", "issue", "fix"))
_MAX_FINDINGS = 30
_MAX_TEXT_LEN = 4000


def verdict_schema(manifest_sha256: str) -> Dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "schema_version",
            "artifact_manifest_sha256",
            "verdict",
            "findings",
            "checks",
        ],
        "properties": {
            "schema_version": {"type": "integer", "enum": [1]},
            "artifact_manifest_sha256": {"type": "string", "enum": [manifest_sha256]},
            "verdict": {"type": "string", "enum": sorted(VERDICTS)},
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["severity", "location", "issue", "fix"],
                    "properties": {
                        "severity": {"type": "string", "enum": ["blocking", "minor"]},
                        "location": {"type": "string"},
                        "issue": {"type": "string"},
                        "fix": {"type": "string"},
                    },
                },
            },
            "checks": {"type": "array", "items": {"type": "string"}},
        },
    }


def parse_verdict(
    text: str,
    manifest_sha256: str,
    reviewer: str = "",
    reviewer_model: str = "",
) -> ReviewVerdict:
    raw = text or ""
    decoder = json.JSONDecoder()
    parsed: Any = None
    idx = raw.find("{")
    while idx >= 0 and parsed is None:
        try:
            obj, _ = decoder.raw_decode(raw, idx)
            if isinstance(obj, dict) and "artifact_manifest_sha256" in obj:
                parsed = obj
        except ValueError:
            pass
        idx = raw.find("{", idx + 1)

    if not isinstance(parsed, dict) or set(parsed.keys()) != _REQUIRED_KEYS:
        raise ValueError("verdict must contain exactly the five schema fields")
    if type(parsed["schema_version"]) is not int or parsed["schema_version"] != 1:
        raise ValueError("unsupported schema_version")
    if parsed["artifact_manifest_sha256"] != manifest_sha256:
        raise ValueError("different artifact revision")
    if not isinstance(parsed["verdict"], str) or parsed["verdict"] not in VERDICTS:
        raise ValueError("bad verdict")

    findings_raw = parsed["findings"]
    if not isinstance(findings_raw, list) or len(findings_raw) > _MAX_FINDINGS:
        raise ValueError("findings must be a bounded list")

    clean_findings: List[Dict[str, str]] = []
    for item in findings_raw:
        if not isinstance(item, dict) or set(item.keys()) != _FINDING_KEYS:
            raise ValueError("each finding needs severity, location, issue and fix")
        if item["severity"] not in ("blocking", "minor"):
            raise ValueError("invalid finding values")
        for k in _FINDING_KEYS:
            val = item[k]
            if not isinstance(val, str) or not (0 < len(val.strip()) <= _MAX_TEXT_LEN):
                raise ValueError("invalid finding values")
        clean_findings.append({k: item[k] for k in ("severity", "location", "issue", "fix")})

    checks_raw = parsed["checks"]
    if not isinstance(checks_raw, list) or not checks_raw:
        raise ValueError("checks must record at least one specific check")
    clean_checks: List[str] = []
    for c in checks_raw:
        if not isinstance(c, str) or not (0 < len(c.strip()) <= _MAX_TEXT_LEN):
            raise ValueError("checks must record at least one specific check")
        clean_checks.append(c)

    has_blocking = any(f["severity"] == "blocking" for f in clean_findings)
    if parsed["verdict"] == "approve" and has_blocking:
        raise ValueError("approve with blocking findings")
    if parsed["verdict"] != "approve" and not has_blocking:
        raise ValueError("changes/escalation requires an actionable blocking finding")

    return ReviewVerdict(
        schema_version=1,
        artifact_manifest_sha256=parsed["artifact_manifest_sha256"],
        verdict=parsed["verdict"],
        findings=clean_findings,
        checks=clean_checks,
        reviewer=reviewer,
        reviewer_model=reviewer_model,
    )
