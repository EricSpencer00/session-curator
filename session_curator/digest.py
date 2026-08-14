"""Extract a small, cheap digest from a Claude Code session transcript.

A transcript can be hundreds of megabytes. We never read one whole: we take a
bounded slice from each end, which is where the fields that identify a session
actually live (`custom-title` and `last-prompt` records are rewritten
throughout the file, so the tail always carries the most recent copy).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict, field
from pathlib import Path

HEAD_LINES = 300
TAIL_BYTES = 1_000_000


@dataclass
class Digest:
    session_id: str
    path: str
    project: str
    mtime: float
    size_bytes: int

    title: str | None = None
    first_prompt: str | None = None
    last_prompt: str | None = None
    cwd: str | None = None
    git_branch: str | None = None

    pending_prompts: int = 0
    user_turns: int = 0
    assistant_turns: int = 0
    subagents: int = 0
    tools: list[str] = field(default_factory=list)
    had_errors: bool = False

    @property
    def sidecar(self) -> Path:
        """Directory holding this session's subagent transcripts, if any."""
        return Path(self.path).with_suffix("")

    def to_dict(self) -> dict:
        return asdict(self)


def _head_lines(path: Path, count: int) -> list[str]:
    out = []
    with path.open("r", errors="replace") as fh:
        for i, line in enumerate(fh):
            if i >= count:
                break
            out.append(line)
    return out


def _tail_lines(path: Path, nbytes: int) -> list[str]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > nbytes:
            fh.seek(size - nbytes)
            fh.readline()  # drop the partial line we landed in the middle of
        blob = fh.read()
    return blob.decode("utf8", errors="replace").splitlines()


def _pending_prompts(path: Path) -> int:
    """Net prompts typed but never processed.

    The queue is a ledger: `enqueue` adds one, `dequeue` (processed) and
    `remove` (cancelled) each take one away. Only the balance means anything —
    a raw enqueue count is high in every busy session, finished or not. This
    needs the whole file, so it prefilters on a substring and parses only the
    handful of lines that match.
    """
    balance = 0
    with path.open("r", errors="replace") as fh:
        for line in fh:
            if "queue-operation" not in line:
                continue
            try:
                rec = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if rec.get("type") != "queue-operation":
                continue
            if rec.get("operation") == "enqueue":
                balance += 1
            elif rec.get("operation") in ("dequeue", "remove"):
                balance -= 1
    return max(balance, 0)


def _sidecar_stats(sidecar: Path) -> tuple[int, int]:
    """(subagent transcript count, total bytes) for a session's sidecar dir."""
    if not sidecar.is_dir():
        return 0, 0
    count = size = 0
    for child in sidecar.rglob("*.jsonl"):
        count += 1
        try:
            size += child.stat().st_size
        except OSError:
            pass
    return count, size


def _text_of(message: dict) -> str | None:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                return block.get("text")
    return None


def build_digest(path: Path, truncate: int = 400) -> Digest:
    """Read a bounded slice of `path` and summarize it."""
    stat = path.stat()
    digest = Digest(
        session_id=path.stem,
        path=str(path),
        project=path.parent.name,
        mtime=stat.st_mtime,
        size_bytes=stat.st_size,
    )

    head = _head_lines(path, HEAD_LINES)
    tail = _tail_lines(path, TAIL_BYTES)
    # A small file is read twice; dedupe so turn counts aren't doubled.
    lines = head if stat.st_size <= TAIL_BYTES else head + tail

    tools: dict[str, int] = {}
    for raw in lines:
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(rec, dict):
            continue

        kind = rec.get("type")
        if kind == "custom-title":
            digest.title = rec.get("customTitle")
        elif kind == "last-prompt":
            prompt = rec.get("lastPrompt")
            if prompt:
                digest.last_prompt = str(prompt)[:truncate]
        elif kind == "user":
            digest.user_turns += 1
            if digest.first_prompt is None and not rec.get("isSidechain"):
                text = _text_of(rec.get("message") or {})
                if text:
                    digest.first_prompt = text[:truncate]
        elif kind == "assistant":
            digest.assistant_turns += 1
            for block in (rec.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    name = block.get("name")
                    if name:
                        tools[name] = tools.get(name, 0) + 1

        if rec.get("cwd"):
            digest.cwd = rec["cwd"]
        if rec.get("gitBranch"):
            digest.git_branch = rec["gitBranch"]
        if rec.get("error") or rec.get("hookErrors"):
            digest.had_errors = True

    digest.tools = sorted(tools, key=tools.get, reverse=True)[:8]
    digest.pending_prompts = _pending_prompts(path)

    subagents, sidecar_bytes = _sidecar_stats(digest.sidecar)
    digest.subagents = subagents
    digest.size_bytes += sidecar_bytes
    return digest


def iter_digests(projects_root: Path):
    """Yield a Digest per session.

    A session is a top-level `<project>/<id>.jsonl`. Its subagent transcripts
    live in a sibling `<project>/<id>/` directory and belong to it — they are
    never sessions in their own right. `<project>/memory/` is the persistent
    memory store and is not session data at all.
    """
    for path in sorted(projects_root.glob("*/*.jsonl")):
        if "memory" in path.parts[len(projects_root.parts):-1]:
            continue
        try:
            yield build_digest(path)
        except OSError:
            continue
