"""Privacy-safe execution traces with secret redaction and bounded private storage."""

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Union


_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)
_BEARER_RE = re.compile(r"\b(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}", re.I)
_QUERY_TOKEN_RE = re.compile(r"([?&](?:t|token|api_key|apikey|key|access_token)=)[^&\s\"'<>]+", re.I)
_PREFIX_SECRET_RE = re.compile(
    r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_\-]{12,}|AIza[0-9A-Za-z_\-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}|xox[baprs]-[A-Za-z0-9\-]{10,})"
)
_ENV_SECRET_RE = re.compile(
    r"\b([A-Z0-9_]*(?:API_KEY|AUTH_TOKEN|ACCESS_TOKEN|SECRET|PASSWORD)\s*=\s*)(\"[^\"]*\"|'[^']*'|[^\s\"']+)"
)

_FORBIDDEN_BODY_KEYS = frozenset(("prompt", "draft", "raw_prompt", "raw_draft", "system_prompt", "body"))
_SAFE_TRACE_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,80}$")


def redact_text(text: Any) -> str:
    """Strip API keys, bearer tokens, query tokens, env secrets, and PEM keys from text."""
    if text is None:
        return ""
    out = str(text)
    out = _PEM_RE.sub("[REDACTED_PEM_KEY]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    out = _QUERY_TOKEN_RE.sub(r"\1[REDACTED]", out)
    out = _PREFIX_SECRET_RE.sub("[REDACTED]", out)
    out = _ENV_SECRET_RE.sub(r"\1[REDACTED]", out)
    return out


def _sanitize_value(val: Any) -> Any:
    if isinstance(val, str):
        return redact_text(val)
    if isinstance(val, Mapping):
        clean: Dict[str, Any] = {}
        for k, v in val.items():
            ks = str(k)
            if ks.lower() in _FORBIDDEN_BODY_KEYS:
                continue
            clean[ks] = _sanitize_value(v)
        return clean
    if isinstance(val, (list, tuple)):
        return [_sanitize_value(item) for item in val]
    return val


@dataclass
class ExecutionTrace:
    trace_id: str
    ts: str
    task_sha256: str
    category: str
    assessment: Dict[str, Any] = field(default_factory=dict)
    route_decision: Dict[str, Any] = field(default_factory=dict)
    states: List[Dict[str, Any]] = field(default_factory=list)
    checks: List[Dict[str, Any]] = field(default_factory=list)
    verdicts: List[Dict[str, Any]] = field(default_factory=list)
    escalation_reasons: List[str] = field(default_factory=list)
    final_status: str = ""
    budget_calls: int = 0
    latency_sec: float = 0.0
    manifest_sha256: str = ""
    diagnostics: List[str] = field(default_factory=list)

    def to_safe_dict(self) -> Dict[str, Any]:
        raw = asdict(self)
        return _sanitize_value(raw)


class TraceStore:
    """Private (0o700 dir, 0o600 files) trace store bounded to max_traces files."""

    def __init__(self, directory: Union[str, Path], max_traces: int = 200) -> None:
        if max_traces < 1:
            raise ValueError("max_traces must be >= 1")
        self.directory = Path(directory)
        self.max_traces = int(max_traces)
        self._ensure_dir()

    def _ensure_dir(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass

    def _trace_path(self, trace_id: str) -> Path:
        if not isinstance(trace_id, str) or not _SAFE_TRACE_ID_RE.match(trace_id):
            raise ValueError(f"Invalid trace_id: {trace_id!r}")
        if trace_id in (".", "..") or ".." in trace_id:
            raise ValueError(f"Invalid trace_id: {trace_id!r}")
        return self.directory / f"{trace_id}.json"

    def save(self, trace: Union[ExecutionTrace, Mapping[str, Any]]) -> Path:
        self._ensure_dir()
        if isinstance(trace, ExecutionTrace):
            payload = trace.to_safe_dict()
        elif isinstance(trace, Mapping):
            payload = _sanitize_value(dict(trace))
        else:
            raise TypeError("trace must be ExecutionTrace or Mapping")
        trace_id = str(payload.get("trace_id") or "")
        path = self._trace_path(trace_id)

        fd, tmp = tempfile.mkstemp(dir=str(self.directory), prefix=".tmp-trace-", suffix=".json")
        try:
            os.chmod(tmp, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
                f.flush()
            os.replace(tmp, path)
            os.chmod(path, 0o600)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        self._prune()
        return path

    def _prune(self) -> None:
        files = [p for p in self.directory.iterdir() if p.is_file() and p.suffix == ".json" and not p.name.startswith(".tmp-")]
        if len(files) <= self.max_traces:
            return
        files.sort(key=lambda p: (p.stat().st_mtime_ns, p.name))
        excess = len(files) - self.max_traces
        for old in files[:excess]:
            try:
                old.unlink()
            except OSError:
                pass

    def get(self, trace_id: str) -> Optional[Dict[str, Any]]:
        try:
            path = self._trace_path(trace_id)
        except ValueError:
            return None
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def list_recent(self, limit: int = 50) -> List[Dict[str, Any]]:
        if not self.directory.is_dir():
            return []
        files = [p for p in self.directory.iterdir() if p.is_file() and p.suffix == ".json" and not p.name.startswith(".tmp-")]
        files.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        out: List[Dict[str, Any]] = []
        for p in files[: max(0, int(limit))]:
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    out.append(data)
            except (OSError, ValueError):
                continue
        return out
