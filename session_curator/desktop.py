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
from datetime import datetime, timezone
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
    idle_days: float | None
    turns: int
    transcript: Path | None
    is_running: bool = False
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


def _activity_timestamp(value) -> float | None:
    """Parse the numeric and ISO-8601 timestamps used by desktop stores."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        value = float(value)
        return value / 1000 if value > 10_000_000_000 else value
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        numeric = float(text)
    except ValueError:
        numeric = None
    if numeric is not None:
        return numeric / 1000 if numeric > 10_000_000_000 else numeric
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def load_store(
    store: Path | None = None,
    projects: Path | None = None,
    now: float | None = None,
) -> list[Session]:
    """Load active desktop entries and join them to their transcript, if present."""
    store = STORE if store is None else Path(store)
    projects = PROJECTS if projects is None else Path(projects)
    now = time.time() if now is None else now
    out = []
    for path in sorted(store.glob("*/*/local_*.json")):
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        if raw.get("isArchived"):
            continue
        cli = raw.get("cliSessionId")
        activity = _activity_timestamp(raw.get("lastActivityAt"))
        out.append(
            Session(
                session_id=raw.get("sessionId", path.stem),
                cli_session_id=cli,
                cwd=raw.get("cwd", ""),
                title=raw.get("title") or "",
                idle_days=None if activity is None else (now - activity) / 86400,
                turns=raw.get("completedTurns", 0),
                transcript=_find_transcript(cli, projects),
                is_running=raw.get("isRunning") is True,
            )
        )
    return out


def _find_transcript(cli_session_id: str | None, projects: Path) -> Path | None:
    if not cli_session_id:
        return None
    if not projects.is_dir():
        return None
    for project in sorted(projects.iterdir()):
        candidate = project / f"{cli_session_id}.jsonl"
        if candidate.is_file():
            return candidate
    return None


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
        session.reasons.clear()
        session.edited.clear()
        read_tail(session)
        reasons = session.reasons
        if session.is_running:
            reasons.append("currently running")
        elif session.idle_days is None:
            reasons.append("last activity is unavailable")
        elif session.idle_days < min_idle_days:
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


def _record(session: Session) -> dict:
    return {
        "session_id": session.session_id,
        "cli_session_id": session.cli_session_id,
        "title": session.title,
        "cwd": session.cwd,
        "idle_days": None if session.idle_days is None else round(session.idle_days, 3),
        "turns": session.turns,
        "is_running": session.is_running,
        "transcript": str(session.transcript) if session.transcript else None,
        "reasons": list(session.reasons),
    }


def build_plan(
    sessions: list[Session],
    min_idle_days: float = 3.0,
    created_at: str | None = None,
) -> dict:
    """Build a stable, reviewable plan without changing the desktop store."""
    if min_idle_days < 0:
        raise ValueError("min_idle_days must be non-negative")
    triage(sessions, min_idle_days=min_idle_days)
    ordered = sorted(sessions, key=lambda session: session.session_id)
    targets = [session for session in ordered if not session.reasons]
    kept = [session for session in ordered if session.reasons]
    return {
        "schema_version": 1,
        "created_at": created_at or datetime.now(timezone.utc).isoformat(),
        "idle_days": min_idle_days,
        "total_scanned": len(ordered),
        "to_archive": len(targets),
        "targets": [_record(session) for session in targets],
        "kept": [_record(session) for session in kept],
    }
