"""Triage the desktop app's session list.

Separate store from the transcripts in ``~/.claude/projects/``: the desktop app keeps one
small JSON per session under Application Support. See ``docs/desktop-sessions.md``.

This module only decides. It does not archive, because writing ``isArchived`` in those
files has no effect while the app is running — the app serves the list from memory and
overwrites the edit. Archiving goes through the app's own ``archive_session`` tool, so the
job here is to hand an agent a target list it can act on.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

STORE = Path.home() / "Library/Application Support/Claude/claude-code-sessions"
PROJECTS = Path.home() / ".claude/projects"

WRITE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}

# An assistant turn that ends by putting the ball back in the user's court.
OPEN_QUESTION = re.compile(
    r"(want me to|should i|shall i|do you want|let me know|say the word|tell me which"
    r"|which (one|of these)|ready when you|confirm|your call|up to you|need(s)? your"
    r"|waiting on you|awaiting your|blocked on)",
    re.I,
)
UNFINISHED = re.compile(
    r"\b(is blocked|cannot proceed|could not|still failing|left unfinished|did not finish"
    r"|next step is yours)\b",
    re.I,
)


@dataclass
class Session:
    session_id: str
    cli_session_id: str | None
    cwd: str
    title: str
    idle_days: float
    turns: int
    transcript: Path | None
    edited: set[str] = field(default_factory=set)
    last_role: str | None = None
    last_text: str = ""
    reasons: list[str] = field(default_factory=list)

    @property
    def is_worktree(self) -> bool:
        return "/.claude/worktrees/" in self.cwd

    @property
    def is_shell(self) -> bool:
        """Transcript already deleted by cleanupPeriodDays — nothing left to resume."""
        return self.transcript is None


def load_store(store: Path = STORE) -> list[Session]:
    now = time.time()
    out = []
    for path in sorted(store.glob("*/*/local_*.json")):
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if raw.get("isArchived"):
            continue
        cli = raw.get("cliSessionId")
        out.append(
            Session(
                session_id=raw.get("sessionId", path.stem),
                cli_session_id=cli,
                cwd=raw.get("cwd", ""),
                title=raw.get("title") or "",
                idle_days=(now - raw.get("lastActivityAt", 0) / 1000) / 86400,
                turns=raw.get("completedTurns", 0),
                transcript=_find_transcript(cli),
            )
        )
    return out


def _find_transcript(cli_session_id: str | None) -> Path | None:
    if not cli_session_id:
        return None
    hits = list(PROJECTS.glob(f"*/{cli_session_id}.jsonl"))
    return hits[0] if hits else None


def read_tail(session: Session) -> None:
    """Fill in edited paths and how the conversation ended."""
    if session.transcript is None:
        return
    last_text = ""
    last_role = None
    with session.transcript.open(errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = event.get("type")
            if kind not in ("assistant", "user"):
                continue
            last_role = kind
            if kind != "assistant":
                continue
            content = (event.get("message") or {}).get("content")
            if not isinstance(content, list):
                continue
            texts = []
            for block in content:
                if block.get("type") == "text":
                    texts.append(block.get("text", ""))
                elif block.get("type") == "tool_use" and block.get("name") in WRITE_TOOLS:
                    inputs = block.get("input") or {}
                    path = inputs.get("file_path") or inputs.get("notebook_path")
                    if path:
                        session.edited.add(os.path.normpath(path))
            if texts:
                last_text = "\n".join(texts)
    session.last_role = last_role
    session.last_text = last_text


def _dirty_paths(cwd: str) -> set[str]:
    if not os.path.isdir(cwd):
        return set()
    try:
        porcelain = subprocess.run(
            ["git", "-C", cwd, "status", "--porcelain"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return set()
    if porcelain.returncode != 0:
        return set()
    out = set()
    for line in porcelain.stdout.splitlines():
        path = line[3:].strip().strip('"')
        if "->" in path:
            path = path.split("->")[-1].strip()
        out.add(os.path.normpath(os.path.join(cwd, path)))
    return out


def _worktree_holds_work(cwd: str) -> bool:
    """Uncommitted changes or unpushed commits inside a live worktree."""
    if not os.path.isdir(cwd):
        return False
    if _dirty_paths(cwd):
        return True
    # Only this worktree's own HEAD. `--branches` would scan every local branch in
    # the repo, so one unpushed branch elsewhere would pin every worktree. Works for
    # a detached HEAD too, which is how most agent worktrees are left.
    try:
        unpushed = subprocess.run(
            ["git", "-C", cwd, "log", "--oneline", "HEAD", "--not", "--remotes"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return True  # can't prove it is safe, so keep it
    if unpushed.returncode != 0:
        return True
    return bool(unpushed.stdout.strip())


def _tail(text: str, limit: int = 800) -> str:
    """Last words of a turn, minus trailing citations and tables."""
    lines = [line for line in text.strip().splitlines() if line.strip()]
    while lines and re.match(r"^\s*(sources?:|\||\[|>|-{3,})", lines[-1], re.I):
        lines.pop()
    return "\n".join(lines)[-limit:]


def triage(sessions: list[Session], min_idle_days: float = 3.0) -> list[Session]:
    """Annotate each session with reasons to keep it. No reasons means archive."""
    dirty_cache: dict[str, set[str]] = {}
    for session in sessions:
        read_tail(session)
        reasons = session.reasons
        if session.idle_days < min_idle_days:
            reasons.append("recently active")
        if session.is_worktree and _worktree_holds_work(session.cwd):
            reasons.append("worktree holds uncommitted or unpushed work")
        if session.is_shell:
            # Nothing to inspect and nothing to lose; age alone decides.
            continue
        if session.last_role == "user":
            reasons.append("ends on an unanswered message")
        if session.cwd not in dirty_cache:
            dirty_cache[session.cwd] = _dirty_paths(session.cwd)
        if session.edited & dirty_cache[session.cwd]:
            reasons.append("edited files are still uncommitted")
        tail = _tail(session.last_text)
        if OPEN_QUESTION.search(tail) or re.search(r"\?\s*$", tail):
            reasons.append("ends by asking you something")
        if UNFINISHED.search(tail):
            reasons.append("ends flagging an unfinished step")
    return sessions
