"""Cryptographic artifact manifest and tampering/binding verification."""

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Sequence, Union

from aigc.core.budget import Blocked
from aigc.core.contracts import Artifact, DeterministicReport


ARTIFACT_LIMIT = 512 * 1024
MAX_ARTIFACT_FILES = 50


def sha(*parts: str) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(str(p).encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def _validation_dict(validation: Union[DeterministicReport, Mapping[str, Any], None]) -> Dict[str, Any]:
    if validation is None:
        return {"passed": True, "executed": False, "checks": [], "summary": ""}
    if isinstance(validation, DeterministicReport):
        return {
            "passed": bool(validation.passed),
            "executed": bool(validation.executed),
            "checks": [
                {
                    "name": c.name,
                    "passed": bool(c.passed),
                    "executed": bool(c.executed),
                    "detail": c.detail,
                }
                for c in validation.checks
            ],
            "summary": validation.summary,
        }
    return dict(validation)


def artifact_manifest(source: Union[str, Path, Sequence[Artifact]]) -> List[Dict[str, Any]]:
    files: List[Dict[str, Any]] = []
    total_size = 0
    if isinstance(source, (str, Path)):
        workspace = Path(source)
        if not workspace.exists():
            return []
        for p in sorted(workspace.rglob("*")):
            if p.is_symlink():
                raise Blocked(f"artifact symlinks are unsupported: {p.relative_to(workspace)}")
            if p.is_dir():
                continue
            if not p.is_file():
                raise Blocked(f"unsupported artifact type: {p.relative_to(workspace)}")
            sz = p.stat().st_size
            total_size += sz
            if total_size > ARTIFACT_LIMIT or len(files) >= MAX_ARTIFACT_FILES:
                raise Blocked("artifact review limit exceeded (50 files / 512 KiB)")
            data = p.read_bytes()
            files.append(
                {
                    "path": p.relative_to(workspace).as_posix(),
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
        return files

    for art in sorted(source, key=lambda a: a.path):
        total_size += int(art.bytes)
        if total_size > ARTIFACT_LIMIT or len(files) >= MAX_ARTIFACT_FILES:
            raise Blocked("artifact review limit exceeded (50 files / 512 KiB)")
        files.append(
            {
                "path": art.path,
                "bytes": int(art.bytes),
                "sha256": art.sha256,
            }
        )
    return files


def build_manifest(
    task: str,
    criteria: str,
    draft: str,
    artifacts: Union[str, Path, Sequence[Artifact]] = (),
    validation: Union[DeterministicReport, Mapping[str, Any], None] = None,
) -> Dict[str, Any]:
    files = artifact_manifest(artifacts)
    val_dict = _validation_dict(validation)
    payload: Dict[str, Any] = {
        "task_sha256": sha(task),
        "criteria_sha256": sha(criteria),
        "draft_sha256": sha(draft),
        "files": files,
        "validation": val_dict,
    }
    return dict(payload, artifact_manifest_sha256=sha(canonical(payload)))


def verify_artifact_binding(
    manifest: Mapping[str, Any],
    task: str,
    criteria: str,
    draft: str,
    artifacts: Union[str, Path, Sequence[Artifact]] = (),
    validation: Union[DeterministicReport, Mapping[str, Any], None] = None,
) -> bool:
    if not isinstance(manifest, Mapping):
        return False
    expected_val = validation if validation is not None else manifest.get("validation")
    try:
        recomputed = build_manifest(task, criteria, draft, artifacts, expected_val)
    except Blocked:
        return False
    for key in (
        "task_sha256",
        "criteria_sha256",
        "draft_sha256",
        "files",
        "validation",
        "artifact_manifest_sha256",
    ):
        if manifest.get(key) != recomputed.get(key):
            return False
    return True
