"""Attachment sniffing, upload path safety, PDF extraction, and prompt descriptions."""

import shutil
import subprocess
from pathlib import Path

from aigc import config


def sniff(path: Path):
    """Return (kind, mime) from the file's first bytes: image | pdf | text | other."""
    with open(path, "rb") as f:
        head = f.read(4096)
    for magic, mime in config.IMAGE_MAGIC:
        if head.startswith(magic):
            return "image", mime
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image", "image/webp"
    if head.startswith(b"%PDF"):
        return "pdf", "application/pdf"
    if path.stat().st_size <= 2_000_000 and b"\x00" not in head:
        try:
            path.read_bytes().decode("utf-8")
            return "text", "text/plain; charset=utf-8"
        except UnicodeDecodeError:
            pass
    return "other", "application/octet-stream"


def chat_upload_dir(chat_id: str) -> Path:
    return config.UPLOADS_DIR / chat_id


def attachment_path(chat_id: str, a: dict) -> Path:
    p = (chat_upload_dir(chat_id) / a["file"]).resolve()
    if chat_upload_dir(chat_id).resolve() not in p.parents:
        raise ValueError("bad attachment path")
    return p


def extract_pdf_text(path: Path):
    """PDF → text with poppler's pdftotext when installed (Termux: pkg install poppler). Cached next to the file."""
    out = path.with_name(path.name + ".txt")
    if out.exists():
        return out.read_text(encoding="utf-8", errors="replace")
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "-layout", "-q", str(path), "-"], capture_output=True, timeout=90,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = r.stdout.decode("utf-8", errors="replace").strip()
    if r.returncode != 0 or not text:
        return None
    out.write_text(text, encoding="utf-8")
    return text


def format_attachment_pointer(a: dict) -> str:
    """Compact 1-line pointer for historical (Turn 2+) attachments instead of re-inlining file contents."""
    name = a.get("name") or a.get("file") or "attachment"
    size = a.get("size", 0)
    kind = a.get("kind") or "other"
    att_id = a.get("id") or "unknown"
    return f"[Attachment pointer: {name} ({size} bytes, kind={kind}, id={att_id}) — attached earlier; ask to inspect if needed]"


def describe_attachment(chat_id, a, pointer_only=False):
    """Prompt text for one attachment; the text of text files and PDFs is pasted in so every CLI can use it.

    When `pointer_only=True` (used for historical prior-turn attachments on Turn 2+), returns a compact
    1-line pointer instead of re-inlining up to 40 KB of file contents or re-attaching images.
    """
    try:
        path = attachment_path(chat_id, a)
    except ValueError:
        return f"[attachment {a.get('name')} unavailable]", None
    if pointer_only:
        meta = dict(a)
        if meta.get("size") is None:
            try:
                meta["size"] = path.stat().st_size
            except OSError:
                meta["size"] = 0
        return format_attachment_pointer(meta), None
    name, kind = a.get("name", path.name), a.get("kind")
    if kind == "image":
        return f"[attached image: {name} — saved at {path}]", str(path)
    content = None
    if kind == "text":
        content = path.read_text(encoding="utf-8", errors="replace")
    elif kind == "pdf":
        content = extract_pdf_text(path)
    if content:
        cut = len(content) > config.INLINE_TEXT_MAX
        content = content[:config.INLINE_TEXT_MAX] + ("\n[… truncated …]" if cut else "")
        label = "PDF (text extracted)" if kind == "pdf" else "file"
        return f"[attached {label}: {name} — saved at {path}]\n<<<\n{content}\n>>>", None
    if kind == "pdf":
        return f"[attached PDF: {name} — saved at {path}; open it with your file-reading tool if you have one]", None
    return f"[attached file: {name} ({a.get('size', 0)} bytes) — saved at {path}]", None
