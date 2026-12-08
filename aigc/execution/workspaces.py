"""Workspace directory snapshot diffing and Approve-Writes git worktree management."""

from dataclasses import dataclass, field
import difflib
import hashlib
import hmac
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from aigc import config

DEFAULT_MAX_DIFF_BYTES = 200_000
DEFAULT_DIFF_PREVIEW_CHARS = 8_000
DEFAULT_GIT_TIMEOUT_SEC = 30.0
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_STRIP_ENV_SUFFIXES = ("_API_KEY", "_AUTH_TOKEN", "_ACCESS_TOKEN")
_SNAPSHOT_BASE_PREFIX = "."
_SNAPSHOT_BASE_SUFFIX = ".aigc-base"
_AUTO_WORKTREE_ROOT_PREFIX = "aigc-wt-"


class WorktreeError(RuntimeError):
    """Raised when a git worktree or patch apply operation fails closed."""


def snapshot_dir(root):
    """lstat of everything under root (capped). path -> (is_dir, size, mtime_ns, ctime_ns, mode, inode) or None."""
    root = Path(root)
    entries, capped, stack = {}, False, [root]
    while stack and not capped:
        d = stack.pop()
        try:
            items = list(os.scandir(d))
        except OSError:
            if d != root:
                entries[os.path.relpath(d, root)] = None
            continue
        for e in items:
            if len(entries) >= config.SNAP_MAX_ENTRIES:
                capped = True
                break
            rel = os.path.relpath(e.path, root)
            try:
                st = e.stat(follow_symlinks=False)
            except OSError:
                entries[rel] = None
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
            entries[rel] = (is_dir, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode, st.st_ino)
            if is_dir and e.name not in config.SNAP_SKIP_DIRS:
                stack.append(Path(e.path))
    return {"root": str(root), "entries": entries, "capped": capped}


def diff_snapshots(before, after):
    """{'created': [...], 'modified': [...], 'deleted': [...], 'unreadable': [...]} (folders only when created/deleted)."""
    b, a = before["entries"], after["entries"]
    out = {"created": [], "modified": [], "deleted": [], "unreadable": []}
    for p in sorted(set(b) | set(a)):
        if p not in b:
            out["unreadable" if a[p] is None else "created"].append(p + ("/" if a[p] and a[p][0] else ""))
        elif p not in a:
            out["deleted"].append(p + ("/" if b[p] and b[p][0] else ""))
        elif a[p] is None:
            if b[p] is not None:
                out["unreadable"].append(p)
        elif b[p] is None or (not a[p][0] and a[p] != b[p]) or (a[p][0] != b[p][0]):
            out["modified"].append(p)
    out["capped"] = before["capped"] or after["capped"]
    return out


def files_note(diff, root, who, outcome):
    """One line for the chat (and for the AIs' history), or "" when nothing changed."""
    parts, shown = [], 0
    for key, label in (("created", "created"), ("modified", "modified"), ("deleted", "deleted"), ("unreadable", "unreadable")):
        names = diff[key]
        if not names:
            continue
        take = names[:max(0, config.FILES_NOTE_MAX - shown)]
        shown += len(take)
        more = len(names) - len(take)
        parts.append(f"{label} " + ", ".join(take) + (f" (+{more} more)" if more else ""))
    if not parts:
        return ""
    end = {"ok": "", "pass": "", "error": " (the turn ended with an error)", "stopped": " (the turn was stopped)"}.get(outcome, "")
    cap = " Only the first 5000 entries were checked." if diff.get("capped") else ""
    return (f"Files changed in {root} during {who}'s turn{end}: " + "; ".join(parts) + "." + cap +
            " Only this folder is checked; changes elsewhere on the device aren't listed.")


def _git_env() -> Dict[str, str]:
    """Build a sanitized environment for git subprocesses (strips secret tokens, disables prompts)."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().endswith(_STRIP_ENV_SUFFIXES)
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    input_bytes: Optional[bytes] = None,
    timeout: float = DEFAULT_GIT_TIMEOUT_SEC,
) -> Tuple[int, bytes, bytes]:
    proc = subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        cwd=str(cwd),
        input=input_bytes,
        capture_output=True,
        timeout=timeout,
        stdin=subprocess.DEVNULL if input_bytes is None else None,
        env=_git_env(),
    )
    return proc.returncode, proc.stdout, proc.stderr


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _validate_session_id(session_id: Any) -> str:
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        raise ValueError(
            f"Invalid session_id {session_id!r}: must match [A-Za-z0-9._-]{{1,64}}"
        )
    if session_id in (".", "..") or ".." in session_id:
        raise ValueError(f"Invalid session_id {session_id!r}: path traversal segments are forbidden")
    return session_id


def _validate_git_ref(ref: str, name: str = "base_ref") -> str:
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError(f"{name} must be a non-empty string")
    ref = ref.strip()
    if ref.startswith("-") or "\x00" in ref or "\n" in ref or "\r" in ref:
        raise ValueError(f"Invalid {name}: {ref!r}")
    return ref


def _validate_rel_path(rel: str) -> Path:
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise ValueError(f"Invalid relative path: {rel!r}")
    if rel.startswith("/") or rel.startswith("\\"):
        raise ValueError(f"Absolute path forbidden in patch: {rel!r}")
    # Normalize POSIX-style git paths and reject traversal or .git writes.
    norm = rel.replace("\\", "/")
    parts = Path(norm).parts
    if not parts:
        raise ValueError(f"Empty path forbidden in patch: {rel!r}")
    for part in parts:
        if part in ("", ".", ".."):
            raise ValueError(f"Path traversal segment forbidden in patch: {rel!r}")
        if part.lower() == ".git":
            raise ValueError(f"Modifying .git internals is forbidden: {rel!r}")
    return Path(*parts)


def _ensure_safe_path_in_root(root: Path, rel_path: Path, *, check_source_symlink: bool = True) -> Path:
    """Verify rel_path stays strictly inside root and no symlink escapes root."""
    root_resolved = root.resolve()
    cur = root_resolved
    for part in rel_path.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            target = os.readlink(cur)
            if os.path.isabs(target):
                raise ValueError(f"Symlink ancestor escapes workspace: {rel_path}")
            resolved = cur.resolve()
            if not _is_within(resolved, root_resolved):
                raise ValueError(f"Symlink ancestor escapes workspace: {rel_path}")
        elif cur.exists():
            if not _is_within(cur.resolve(), root_resolved):
                raise ValueError(f"Path escapes workspace: {rel_path}")

    full = root_resolved / rel_path
    if check_source_symlink and full.is_symlink():
        target = os.readlink(full)
        if os.path.isabs(target):
            raise ValueError(f"Symlink escapes workspace: {rel_path} -> {target}")
        resolved_target = (full.parent / target).resolve()
        if not _is_within(resolved_target, root_resolved):
            raise ValueError(f"Symlink escapes workspace: {rel_path} -> {target}")
    else:
        resolved_full = full.resolve()
        if not _is_within(resolved_full, root_resolved):
            raise ValueError(f"Path escapes workspace: {rel_path}")
    return full


def _snapshot_base_dir(worktree_dir: Path) -> Path:
    return worktree_dir.parent / f"{_SNAPSHOT_BASE_PREFIX}{worktree_dir.name}{_SNAPSHOT_BASE_SUFFIX}"


def _rmtree_onerror(func, path, _exc_info):
    try:
        if os.path.isdir(path):
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        else:
            os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
        func(path)
    except OSError:
        pass


def _bound_diff_text(full_text: str, max_diff_bytes: int) -> Tuple[str, int, bool]:
    cap = max(512, int(max_diff_bytes or DEFAULT_MAX_DIFF_BYTES))
    full_bytes = full_text.encode("utf-8")
    total_bytes = len(full_bytes)
    if total_bytes <= cap:
        return full_text, total_bytes, False
    marker = f"\n... [DIFF TRUNCATED: included <= {cap} of {total_bytes} bytes] ..."
    marker_b = marker.encode("utf-8")
    budget = max(64, cap - len(marker_b))
    clipped = full_bytes[:budget].decode("utf-8", errors="ignore").rstrip()
    return clipped + marker, total_bytes, True


def _make_diff_preview(diff_text: str, max_chars: int = DEFAULT_DIFF_PREVIEW_CHARS) -> str:
    limit = max(64, int(max_chars or DEFAULT_DIFF_PREVIEW_CHARS))
    if len(diff_text) <= limit:
        return diff_text
    marker = f"\n... [PREVIEW TRUNCATED: {len(diff_text)} chars total]"
    budget = max(0, limit - len(marker))
    return diff_text[:budget].rstrip() + marker


def _status_code_to_name(code: str) -> str:
    if not code:
        return "modified"
    c = code[0].upper()
    if c == "A":
        return "added"
    if c == "D":
        return "deleted"
    if c == "R":
        return "renamed"
    if c == "C":
        return "copied"
    return "modified"


def _parse_numstat_z(raw: bytes) -> Dict[str, Tuple[int, int]]:
    stats: Dict[str, Tuple[int, int]] = {}
    if not raw:
        return stats
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        parts = tok.split(b"\t", 2)
        if len(parts) < 3:
            continue
        ins_b, del_b, path_b = parts
        ins = int(ins_b) if ins_b.isdigit() else 0
        dels = int(del_b) if del_b.isdigit() else 0
        if path_b == b"":
            # Rename/copy format under -z: "<ins>\t<del>\t\0<old>\0<new>\0"
            if i + 1 < len(tokens):
                new_path = tokens[i + 1].decode("utf-8", errors="replace")
                i += 2
                stats[new_path] = (ins, dels)
        else:
            path = path_b.decode("utf-8", errors="replace")
            stats[path] = (ins, dels)
    return stats


def _parse_name_status_z(raw: bytes) -> Dict[str, str]:
    statuses: Dict[str, str] = {}
    if not raw:
        return statuses
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        code = tok.decode("utf-8", errors="replace")
        if code.startswith(("R", "C")):
            if i + 1 < len(tokens):
                new_path = tokens[i + 1].decode("utf-8", errors="replace")
                i += 2
                statuses[new_path] = _status_code_to_name(code)
        else:
            if i < len(tokens):
                path = tokens[i].decode("utf-8", errors="replace")
                i += 1
                statuses[path] = _status_code_to_name(code)
    return statuses


def _parse_untracked_porcelain_z(raw: bytes) -> List[str]:
    untracked: List[str] = []
    if not raw:
        return untracked
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if len(tok) < 4:
            continue
        code = tok[:2].decode("utf-8", errors="replace")
        path = tok[3:].decode("utf-8", errors="replace")
        if code == "??":
            untracked.append(path)
        elif code[0] in ("R", "C") or code[1] in ("R", "C"):
            # Porcelain v1 -z puts original path in the next NUL token for renames/copies.
            i += 1
    return sorted(untracked)


def _format_untracked_diff(
    wt: Path,
    rel: str,
    byte_budget: int,
) -> Tuple[str, int, bool]:
    """Generate a bounded unified diff snippet for a single untracked file without following escaping symlinks."""
    rel_path = _validate_rel_path(rel)
    fpath = wt / rel_path
    try:
        st = fpath.lstat()
    except OSError:
        return "", 0, False

    if stat.S_ISLNK(st.st_mode):
        target = os.readlink(fpath)
        hunk = (
            f"diff --git a/{rel} b/{rel}\n"
            f"new file mode 120000\n"
            f"--- /dev/null\n"
            f"+++ b/{rel}\n"
            f"@@ -0,0 +1 @@\n"
            f"+{target}"
        )
        return hunk, 1, False

    if not stat.S_ISREG(st.st_mode):
        return "", 0, False

    mode_str = "100755" if (st.st_mode & stat.S_IXUSR) else "100644"
    read_limit = max(4096, byte_budget + 1)
    try:
        with fpath.open("rb") as fh:
            raw = fh.read(read_limit)
    except OSError:
        return "", 0, False

    was_capped = len(raw) > byte_budget or st.st_size > byte_budget
    if b"\x00" in raw[:4096]:
        hunk = (
            f"diff --git a/{rel} b/{rel}\n"
            f"new file mode {mode_str}\n"
            f"Binary file (new, {st.st_size} bytes)"
        )
        return hunk, 0, was_capped

    text = raw[:byte_budget].decode("utf-8", errors="replace")
    lines = text.splitlines()
    if not lines:
        hunk = (
            f"diff --git a/{rel} b/{rel}\n"
            f"new file mode {mode_str}\n"
            f"--- /dev/null\n"
            f"+++ b/{rel}"
        )
        return hunk, 0, was_capped

    body = "\n".join("+" + ln for ln in lines)
    hunk = (
        f"diff --git a/{rel} b/{rel}\n"
        f"new file mode {mode_str}\n"
        f"--- /dev/null\n"
        f"+++ b/{rel}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n"
        f"{body}"
    )
    return hunk, len(lines), was_capped


def _resolve_diff_base(wt: Path, base_commit: str = "") -> str:
    if base_commit:
        ref = _validate_git_ref(base_commit, "base_commit")
        rc, out, err = _run_git(wt, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
        if rc != 0:
            raise WorktreeError(f"Invalid base_commit {ref!r} in {wt}: {err.decode('utf-8', errors='replace').strip()}")
        return out.decode("utf-8", errors="replace").strip()
    rc, out, _ = _run_git(wt, ["rev-parse", "--verify", "HEAD^{commit}"])
    if rc == 0:
        return out.decode("utf-8", errors="replace").strip()
    return ""


def is_git_repo(repo_dir: Any) -> bool:
    """Return True iff repo_dir is an existing directory inside a git working tree."""
    if not repo_dir:
        return False
    try:
        repo = Path(repo_dir).expanduser().resolve()
    except OSError:
        return False
    if not repo.is_dir():
        return False
    try:
        rc, out, _ = _run_git(repo, ["rev-parse", "--is-inside-work-tree"], timeout=10.0)
    except (OSError, subprocess.SubprocessError):
        return False
    return rc == 0 and out.decode("utf-8", errors="replace").strip() == "true"


@dataclass
class WorktreeSession:
    """Metadata for an isolated Approve-Writes worktree or snapshot workspace."""

    session_id: str
    mode: str
    repo_dir: str
    worktree_dir: str
    base_ref: str = "HEAD"
    base_commit: str = ""
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "session_id": self.session_id,
            "mode": self.mode,
            "repo_dir": self.repo_dir,
            "worktree_dir": self.worktree_dir,
            "base_ref": self.base_ref,
            "base_commit": self.base_commit,
            "created_at": float(self.created_at),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "WorktreeSession":
        if not isinstance(data, Mapping):
            raise ValueError("WorktreeSession data must be a mapping")
        return cls(
            session_id=str(data.get("session_id") or ""),
            mode=str(data.get("mode") or "git"),
            repo_dir=str(data.get("repo_dir") or ""),
            worktree_dir=str(data.get("worktree_dir") or ""),
            base_ref=str(data.get("base_ref") or "HEAD"),
            base_commit=str(data.get("base_commit") or ""),
            created_at=float(data.get("created_at") or 0.0),
        )


def create_worktree(
    repo_dir: Any,
    session_id: str,
    base_ref: str = "HEAD",
    worktrees_root: Optional[Any] = None,
) -> Dict[str, Any]:
    """Create an isolated detached git worktree (or snapshot copy fallback for non-git folders)."""
    sid = _validate_session_id(session_id)
    repo = Path(repo_dir).expanduser().resolve()
    if not repo.is_dir():
        raise ValueError(f"Repository folder does not exist: {repo}")

    auto_root: Optional[Path] = None
    if worktrees_root is None:
        auto_root = Path(tempfile.mkdtemp(prefix=_AUTO_WORKTREE_ROOT_PREFIX)).resolve()
        root = auto_root
    else:
        root = Path(worktrees_root).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)

    wt_dir = (root / sid).resolve()
    if not _is_within(wt_dir, root) or wt_dir == root:
        if auto_root is not None:
            shutil.rmtree(auto_root, ignore_errors=True)
        raise ValueError(f"Worktree path escapes staging root: {sid!r}")
    if wt_dir == repo:
        if auto_root is not None:
            shutil.rmtree(auto_root, ignore_errors=True)
        raise ValueError("Worktree path must not equal repo_dir")
    if wt_dir.exists() or wt_dir.is_symlink():
        raise FileExistsError(f"Worktree destination already exists: {wt_dir}")

    created_at = time.time()

    if is_git_repo(repo):
        ref = _validate_git_ref(base_ref, "base_ref")
        rc, out, err = _run_git(repo, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
        if rc != 0:
            if auto_root is not None:
                shutil.rmtree(auto_root, ignore_errors=True)
            raise WorktreeError(
                f"Cannot resolve base_ref {ref!r} in {repo}: {err.decode('utf-8', errors='replace').strip()}"
            )
        base_commit = out.decode("utf-8", errors="replace").strip()

        rc_add, _, err_add = _run_git(repo, ["worktree", "add", "--detach", str(wt_dir), base_commit])
        if rc_add != 0:
            if auto_root is not None:
                shutil.rmtree(auto_root, ignore_errors=True)
            raise WorktreeError(
                f"git worktree add failed: {err_add.decode('utf-8', errors='replace').strip()}"
            )

        session = WorktreeSession(
            session_id=sid,
            mode="git",
            repo_dir=str(repo),
            worktree_dir=str(wt_dir),
            base_ref=ref,
            base_commit=base_commit,
            created_at=created_at,
        )
        return session.to_dict()

    # Non-git fallback mode: copy into isolated staging folder + sibling baseline copy for diff/apply.
    base_copy = _snapshot_base_dir(wt_dir)
    if base_copy.exists():
        shutil.rmtree(base_copy, onerror=_rmtree_onerror)
    ignore = shutil.ignore_patterns(*config.SNAP_SKIP_DIRS)
    try:
        shutil.copytree(repo, wt_dir, symlinks=True, ignore=ignore)
        shutil.copytree(wt_dir, base_copy, symlinks=True)
    except Exception:
        shutil.rmtree(wt_dir, ignore_errors=True)
        shutil.rmtree(base_copy, ignore_errors=True)
        if auto_root is not None:
            shutil.rmtree(auto_root, ignore_errors=True)
        raise

    base_snap = snapshot_dir(wt_dir)
    session = WorktreeSession(
        session_id=sid,
        mode="snapshot",
        repo_dir=str(repo),
        worktree_dir=str(wt_dir),
        base_ref=base_ref or "",
        base_commit="",
        created_at=created_at,
    )
    out_dict = session.to_dict()
    out_dict["snapshot"] = base_snap
    return out_dict


def _collect_snapshot_patch(wt: Path, *, max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES) -> Dict[str, Any]:
    base_copy = _snapshot_base_dir(wt)
    if not base_copy.is_dir():
        raise WorktreeError(f"Not a git worktree or snapshot staging workspace: {wt}")

    before = snapshot_dir(base_copy)
    after = snapshot_dir(wt)
    snap_diff = diff_snapshots(before, after)

    files: List[Dict[str, Any]] = []
    untracked_files: List[str] = []
    diff_parts: List[str] = []
    per_file_budget = max(4096, int(max_diff_bytes or DEFAULT_MAX_DIFF_BYTES))
    any_capped = False

    def _read_bounded(p: Path) -> Tuple[Optional[bytes], bool]:
        try:
            st = p.lstat()
        except OSError:
            return None, False
        if stat.S_ISLNK(st.st_mode):
            return os.readlink(p).encode("utf-8", errors="replace"), False
        if not stat.S_ISREG(st.st_mode):
            return None, False
        try:
            with p.open("rb") as fh:
                data = fh.read(per_file_budget + 1)
            return data[:per_file_budget], len(data) > per_file_budget or st.st_size > per_file_budget
        except OSError:
            return None, False

    entries_to_process: List[Tuple[str, str]] = []
    for rel in snap_diff["created"]:
        if not rel.endswith("/"):
            entries_to_process.append((rel, "added"))
    for rel in snap_diff["modified"]:
        if not rel.endswith("/"):
            entries_to_process.append((rel, "modified"))
    for rel in snap_diff["deleted"]:
        if not rel.endswith("/"):
            entries_to_process.append((rel, "deleted"))

    entries_to_process.sort(key=lambda item: item[0])

    for rel, status_name in entries_to_process:
        rel_posix = rel.replace("\\", "/")
        old_p = base_copy / rel
        new_p = wt / rel

        if status_name == "added":
            untracked_files.append(rel_posix)
            hunk, ins, capped = _format_untracked_diff(wt, rel_posix, per_file_budget)
            any_capped = any_capped or capped
            if hunk:
                diff_parts.append(hunk)
            files.append({"path": rel_posix, "status": "added", "insertions": ins, "deletions": 0})
            continue

        old_raw, old_cap = _read_bounded(old_p) if status_name in ("modified", "deleted") else (b"", False)
        new_raw, new_cap = _read_bounded(new_p) if status_name == "modified" else (b"", False)
        any_capped = any_capped or old_cap or new_cap
        old_raw = old_raw or b""
        new_raw = new_raw or b""

        if b"\x00" in old_raw[:4096] or b"\x00" in new_raw[:4096]:
            diff_parts.append(f"diff --git a/{rel_posix} b/{rel_posix}\nBinary files differ")
            files.append({"path": rel_posix, "status": status_name, "insertions": 0, "deletions": 0})
            continue

        old_lines = old_raw.decode("utf-8", errors="replace").splitlines(keepends=True)
        new_lines = new_raw.decode("utf-8", errors="replace").splitlines(keepends=True)
        fromfile = f"a/{rel_posix}" if status_name != "added" else "/dev/null"
        tofile = f"b/{rel_posix}" if status_name != "deleted" else "/dev/null"
        udiff = list(difflib.unified_diff(old_lines, new_lines, fromfile=fromfile, tofile=tofile))
        ins = sum(1 for ln in udiff if ln.startswith("+") and not ln.startswith("+++"))
        dels = sum(1 for ln in udiff if ln.startswith("-") and not ln.startswith("---"))
        if udiff:
            body = "".join(udiff).rstrip("\n")
            diff_parts.append(f"diff --git a/{rel_posix} b/{rel_posix}\n{body}")
        else:
            diff_parts.append(f"diff --git a/{rel_posix} b/{rel_posix}")
        files.append({"path": rel_posix, "status": status_name, "insertions": ins, "deletions": dels})

    raw_diff = "\n".join(diff_parts)
    if raw_diff:
        raw_diff += "\n"
    diff_text, total_bytes, truncated = _bound_diff_text(raw_diff, max_diff_bytes)
    truncated = truncated or any_capped
    patch_sha256 = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()
    insertions = sum(f["insertions"] for f in files)
    deletions = sum(f["deletions"] for f in files)

    return {
        "mode": "snapshot",
        "base_commit": "",
        "files": files,
        "untracked_files": sorted(untracked_files),
        "insertions": insertions,
        "deletions": deletions,
        "files_changed": len(files),
        "diff_text": diff_text,
        "diff_preview": _make_diff_preview(diff_text),
        "patch_sha256": patch_sha256,
        "total_bytes": total_bytes,
        "truncated": truncated,
    }


def collect_patch(
    worktree_dir: Any,
    base_commit: str = "",
    *,
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES,
) -> Dict[str, Any]:
    """Collect unified diff, untracked new files, file stats, and deterministic patch_sha256."""
    wt = Path(worktree_dir).expanduser().resolve()
    if not wt.is_dir():
        raise ValueError(f"Worktree folder does not exist: {wt}")

    if not is_git_repo(wt):
        return _collect_snapshot_patch(wt, max_diff_bytes=max_diff_bytes)

    resolved_base = _resolve_diff_base(wt, base_commit)
    diff_ref_args = [resolved_base] if resolved_base else []

    rc, tracked_raw, err = _run_git(wt, ["diff", "--no-color", "--binary", *diff_ref_args])
    if rc != 0:
        raise WorktreeError(f"git diff failed in {wt}: {err.decode('utf-8', errors='replace').strip()}")
    tracked_diff = tracked_raw.decode("utf-8", errors="replace")

    rc_num, num_raw, _ = _run_git(wt, ["diff", "--no-color", "--numstat", "-z", *diff_ref_args])
    numstat = _parse_numstat_z(num_raw) if rc_num == 0 else {}

    rc_st, st_raw, _ = _run_git(wt, ["diff", "--no-color", "--name-status", "-z", *diff_ref_args])
    name_status = _parse_name_status_z(st_raw) if rc_st == 0 else {}

    rc_un, un_raw, _ = _run_git(wt, ["status", "--porcelain", "-z", "--untracked-files=all"])
    untracked_files = _parse_untracked_porcelain_z(un_raw) if rc_un == 0 else []

    files_map: Dict[str, Dict[str, Any]] = {}
    for path in sorted(set(numstat.keys()) | set(name_status.keys())):
        ins, dels = numstat.get(path, (0, 0))
        files_map[path] = {
            "path": path,
            "status": name_status.get(path, "modified"),
            "insertions": ins,
            "deletions": dels,
        }

    parts: List[str] = []
    if tracked_diff.strip():
        parts.append(tracked_diff.rstrip("\n"))

    cap = max(512, int(max_diff_bytes or DEFAULT_MAX_DIFF_BYTES))
    untracked_capped = False
    for rel in untracked_files:
        hunk, ins, was_capped = _format_untracked_diff(wt, rel, cap)
        untracked_capped = untracked_capped or was_capped
        if hunk:
            parts.append(hunk)
        if rel not in files_map:
            files_map[rel] = {
                "path": rel,
                "status": "added",
                "insertions": ins,
                "deletions": 0,
            }

    files = [files_map[p] for p in sorted(files_map.keys())]
    raw_diff = "\n".join(parts)
    if raw_diff:
        raw_diff += "\n"

    diff_text, total_bytes, truncated = _bound_diff_text(raw_diff, cap)
    truncated = truncated or untracked_capped
    patch_sha256 = hashlib.sha256(diff_text.encode("utf-8")).hexdigest()
    insertions = sum(f["insertions"] for f in files)
    deletions = sum(f["deletions"] for f in files)

    return {
        "mode": "git",
        "base_commit": resolved_base,
        "files": files,
        "untracked_files": untracked_files,
        "insertions": insertions,
        "deletions": deletions,
        "files_changed": len(files),
        "diff_text": diff_text,
        "diff_preview": _make_diff_preview(diff_text),
        "patch_sha256": patch_sha256,
        "total_bytes": total_bytes,
        "truncated": truncated,
    }


def _apply_snapshot_patch(
    repo: Path,
    wt: Path,
    patch: Dict[str, Any],
) -> Dict[str, Any]:
    base_copy = _snapshot_base_dir(wt)
    if not base_copy.is_dir():
        raise WorktreeError(f"Missing snapshot baseline for {wt}")

    # Preflight: validate every path, symlink safety, and conflict status BEFORE writing anything.
    validated: List[Tuple[str, Path, str]] = []
    for entry in patch["files"]:
        rel = entry["path"]
        status_name = entry["status"]
        rel_path = _validate_rel_path(rel)
        if status_name in ("added", "modified"):
            _ensure_safe_path_in_root(wt, rel_path, check_source_symlink=True)
        _ensure_safe_path_in_root(repo, rel_path, check_source_symlink=False)

        dest = repo / rel_path
        base_file = base_copy / rel_path
        if status_name == "added":
            if dest.exists() or dest.is_symlink():
                raise WorktreeError(f"Conflict: file already exists in repository: {rel}")
        else:
            # Verify repo file still matches baseline snapshot (no conflicting concurrent edits).
            if base_file.is_symlink():
                if not dest.is_symlink() or os.readlink(dest) != os.readlink(base_file):
                    raise WorktreeError(f"Conflict: symlink modified in repository: {rel}")
            elif base_file.is_file():
                if not dest.is_file() or dest.is_symlink():
                    raise WorktreeError(f"Conflict: file missing or type changed in repository: {rel}")
                if dest.read_bytes() != base_file.read_bytes():
                    raise WorktreeError(f"Conflict: file modified in repository since snapshot: {rel}")
        validated.append((rel, rel_path, status_name))

    # Apply phase (all preflight checks passed).
    for _rel, rel_path, status_name in validated:
        src = wt / rel_path
        dest = repo / rel_path
        if status_name == "deleted":
            if dest.exists() or dest.is_symlink():
                dest.unlink()
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            if src.is_symlink():
                if dest.exists() or dest.is_symlink():
                    dest.unlink()
                os.symlink(os.readlink(src), dest)
            else:
                shutil.copy2(src, dest)

    return {
        "applied": True,
        "patch_sha256": patch["patch_sha256"],
        "files": patch["files"],
        "insertions": patch["insertions"],
        "deletions": patch["deletions"],
        "files_changed": patch["files_changed"],
    }


def apply_worktree_patch(
    repo_dir: Any,
    worktree_dir: Any,
    base_commit: str = "",
    *,
    expected_sha256: str,
    max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES,
) -> Dict[str, Any]:
    """Fail-closed patch application: verify SHA-256, preflight git apply --check, then apply cleanly."""
    if not isinstance(expected_sha256, str) or not expected_sha256.strip():
        raise ValueError("expected_sha256 is required and must be a non-empty SHA-256 hex digest")
    expected_sha256 = expected_sha256.strip()

    repo = Path(repo_dir).expanduser().resolve()
    wt = Path(worktree_dir).expanduser().resolve()
    if not repo.is_dir():
        raise ValueError(f"Repository folder does not exist: {repo}")
    if not wt.is_dir():
        raise ValueError(f"Worktree folder does not exist: {wt}")
    if repo == wt:
        raise ValueError("repo_dir and worktree_dir must be distinct directories")

    patch = collect_patch(wt, base_commit=base_commit, max_diff_bytes=max_diff_bytes)
    actual_sha = patch["patch_sha256"]
    if not hmac.compare_digest(actual_sha, expected_sha256):
        raise ValueError(
            f"Patch SHA-256 mismatch (expected {expected_sha256}, actual {actual_sha}); refusing to apply"
        )
    if patch.get("truncated"):
        raise WorktreeError(
            "Patch exceeded max_diff_bytes and was truncated; refusing to apply unverified bytes"
        )

    if not patch["files"]:
        return {
            "applied": True,
            "patch_sha256": actual_sha,
            "files": [],
            "insertions": 0,
            "deletions": 0,
            "files_changed": 0,
        }

    if patch["mode"] == "snapshot":
        return _apply_snapshot_patch(repo, wt, patch)

    if not is_git_repo(repo):
        raise WorktreeError(f"Target repository is not a git repo: {repo}")

    resolved_base = patch["base_commit"]
    diff_ref_args = [resolved_base] if resolved_base else []
    rc_diff, tracked_bytes, err_diff = _run_git(wt, ["diff", "--no-color", "--binary", *diff_ref_args])
    if rc_diff != 0:
        raise WorktreeError(f"git diff failed in {wt}: {err_diff.decode('utf-8', errors='replace').strip()}")

    # Preflight 1: validate every file path and symlink safety across tracked and untracked files.
    for entry in patch["files"]:
        rel_path = _validate_rel_path(entry["path"])
        if entry["status"] != "deleted":
            _ensure_safe_path_in_root(wt, rel_path, check_source_symlink=True)
        _ensure_safe_path_in_root(repo, rel_path, check_source_symlink=False)

    # Preflight 2: ensure untracked files won't collide with existing files in repo_dir.
    untracked_rel_paths: List[Path] = []
    for rel in patch["untracked_files"]:
        rel_path = _validate_rel_path(rel)
        _ensure_safe_path_in_root(wt, rel_path, check_source_symlink=True)
        dest = _ensure_safe_path_in_root(repo, rel_path, check_source_symlink=False)
        if dest.exists() or dest.is_symlink():
            raise WorktreeError(f"Untracked file already exists in repository: {rel}")
        untracked_rel_paths.append(rel_path)

    # Preflight 3: git apply --check so conflicting/dirty changes fail cleanly with zero partial writes.
    if tracked_bytes.strip():
        rc_chk, _, err_chk = _run_git(
            repo,
            ["apply", "--check", "--whitespace=nowarn", "-"],
            input_bytes=tracked_bytes,
        )
        if rc_chk != 0:
            raise WorktreeError(
                f"Patch conflict in {repo} (git apply --check failed): "
                f"{err_chk.decode('utf-8', errors='replace').strip()}"
            )

    # Apply phase: tracked diff first, then verified untracked files.
    if tracked_bytes.strip():
        rc_app, _, err_app = _run_git(
            repo,
            ["apply", "--whitespace=nowarn", "-"],
            input_bytes=tracked_bytes,
        )
        if rc_app != 0:
            raise WorktreeError(
                f"git apply failed in {repo}: {err_app.decode('utf-8', errors='replace').strip()}"
            )

    for rel_path in untracked_rel_paths:
        src = wt / rel_path
        dest = repo / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            os.symlink(os.readlink(src), dest)
        else:
            shutil.copy2(src, dest)

    return {
        "applied": True,
        "patch_sha256": actual_sha,
        "files": patch["files"],
        "insertions": patch["insertions"],
        "deletions": patch["deletions"],
        "files_changed": patch["files_changed"],
    }


def discard_worktree(repo_dir: Any, worktree_dir: Any) -> bool:
    """Cleanly remove a git worktree (or snapshot copy) and prune stale git worktree metadata."""
    if not worktree_dir:
        return False
    wt = Path(worktree_dir).expanduser().resolve()
    repo: Optional[Path] = None
    if repo_dir:
        repo = Path(repo_dir).expanduser().resolve()
        if wt == repo:
            raise ValueError("Refusing to discard repo_dir itself")

    removed = False
    repo_is_git = bool(repo is not None and is_git_repo(repo))

    if repo_is_git and repo is not None:
        rc, _, _ = _run_git(repo, ["worktree", "remove", "--force", str(wt)])
        if rc == 0:
            removed = True

    if wt.exists() or wt.is_symlink():
        if wt.is_symlink() or wt.is_file():
            wt.unlink()
        else:
            shutil.rmtree(wt, onerror=_rmtree_onerror)
        removed = True

    base_copy = _snapshot_base_dir(wt)
    if base_copy.exists() or base_copy.is_symlink():
        if base_copy.is_symlink() or base_copy.is_file():
            base_copy.unlink()
        else:
            shutil.rmtree(base_copy, onerror=_rmtree_onerror)
        removed = True

    if repo_is_git and repo is not None:
        _run_git(repo, ["worktree", "prune"])

    # Clean up empty auto-created temp root if applicable.
    try:
        tmp_root = Path(tempfile.gettempdir()).resolve()
        parent = wt.parent
        if parent.name.startswith(_AUTO_WORKTREE_ROOT_PREFIX) and _is_within(parent, tmp_root):
            parent.rmdir()
    except OSError:
        pass

    return removed


class WorktreeManager:
    """Thread-safe manager for Approve-Writes worktree sessions."""

    def __init__(
        self,
        worktrees_root: Optional[Any] = None,
        *,
        max_diff_bytes: int = DEFAULT_MAX_DIFF_BYTES,
    ) -> None:
        self.worktrees_root = Path(worktrees_root).expanduser().resolve() if worktrees_root is not None else None
        self.max_diff_bytes = max(512, int(max_diff_bytes or DEFAULT_MAX_DIFF_BYTES))
        self._lock = threading.Lock()
        self._sessions: Dict[str, WorktreeSession] = {}

    @staticmethod
    def is_git_repo(repo_dir: Any) -> bool:
        return is_git_repo(repo_dir)

    def create_worktree(
        self,
        repo_dir: Any,
        session_id: str,
        base_ref: str = "HEAD",
        worktrees_root: Optional[Any] = None,
    ) -> Dict[str, Any]:
        root = worktrees_root if worktrees_root is not None else self.worktrees_root
        info = create_worktree(repo_dir, session_id, base_ref=base_ref, worktrees_root=root)
        session = WorktreeSession.from_dict(info)
        with self._lock:
            self._sessions[session.session_id] = session
        return info

    def get_session(self, session_id: str) -> Optional[WorktreeSession]:
        with self._lock:
            return self._sessions.get(session_id)

    def list_sessions(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [s.to_dict() for s in self._sessions.values()]

    def collect_patch(
        self,
        worktree_dir: Any,
        base_commit: str = "",
        *,
        max_diff_bytes: Optional[int] = None,
    ) -> Dict[str, Any]:
        cap = self.max_diff_bytes if max_diff_bytes is None else max_diff_bytes
        return collect_patch(worktree_dir, base_commit=base_commit, max_diff_bytes=cap)

    def apply_worktree_patch(
        self,
        repo_dir: Any,
        worktree_dir: Any,
        base_commit: str = "",
        *,
        expected_sha256: str,
        max_diff_bytes: Optional[int] = None,
    ) -> Dict[str, Any]:
        cap = self.max_diff_bytes if max_diff_bytes is None else max_diff_bytes
        return apply_worktree_patch(
            repo_dir,
            worktree_dir,
            base_commit=base_commit,
            expected_sha256=expected_sha256,
            max_diff_bytes=cap,
        )

    def discard_worktree(
        self,
        repo_dir: Any,
        worktree_dir: Any,
        *,
        session_id: str = "",
    ) -> bool:
        removed = discard_worktree(repo_dir, worktree_dir)
        wt_norm = str(Path(worktree_dir).expanduser().resolve()) if worktree_dir else ""
        with self._lock:
            if session_id and session_id in self._sessions:
                self._sessions.pop(session_id, None)
            elif wt_norm:
                drop = [sid for sid, s in self._sessions.items() if s.worktree_dir == wt_norm]
                for sid in drop:
                    self._sessions.pop(sid, None)
        return removed

    def discard_all(self) -> int:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        count = 0
        for s in sessions:
            try:
                if discard_worktree(s.repo_dir, s.worktree_dir):
                    count += 1
            except Exception:
                pass
        return count
