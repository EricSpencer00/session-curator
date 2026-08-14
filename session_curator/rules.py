"""Deterministic rails that run before the classifier.

The classifier is the expensive, fallible step. Everything decidable from
filesystem facts is decided here, which keeps cost down and — more importantly
— means an LLM misfire can never reach a session we already know is precious.
"""

from __future__ import annotations

import fnmatch
import time
from dataclasses import dataclass
from pathlib import Path

from .digest import Digest

KEEP = "keep"
ARCHIVE = "archive"
ASK = "ask"

# Paths whose sessions are never eligible for archiving, whatever their age.
# These are long-running iterative investigations whose context cannot be
# reconstructed by re-explaining the problem to a fresh session.
DEFAULT_PROTECTED = [
    "*prove-TLA*",
    "*tla-prover*",
    "*tlakit*",
    "*/HST*",
    "*hornesci*",
]

# Sessions here are scratch by construction.
DEFAULT_DISPOSABLE = [
    "/private/tmp/*",
    "/tmp/*",
]

TRIVIAL_TURNS = 3


@dataclass
class Verdict:
    decision: str
    reason: str
    rule: str


def _matches(value: str | None, patterns: list[str]) -> bool:
    if not value:
        return False
    return any(fnmatch.fnmatch(value, pat) for pat in patterns)


def is_live_worktree(digest: Digest) -> bool:
    """A worktree session is in flight while its checkout still exists on disk.

    Claude Code deletes the worktree when the work is finished and merged, so a
    directory that is still present means the branch was never wrapped up.
    """
    if "--claude-worktrees-" not in digest.project:
        return False
    return bool(digest.cwd) and Path(digest.cwd).is_dir()


def triage(
    digest: Digest,
    days: int,
    now: float | None = None,
    protected: list[str] | None = None,
    disposable: list[str] | None = None,
) -> Verdict:
    """Classify a session without calling a model. `ask` defers to the classifier."""
    now = time.time() if now is None else now
    protected = DEFAULT_PROTECTED if protected is None else protected
    disposable = DEFAULT_DISPOSABLE if disposable is None else disposable

    age_days = (now - digest.mtime) / 86400
    if age_days < days:
        return Verdict(KEEP, f"touched {age_days:.1f}d ago, under the {days}d threshold", "recent")

    if _matches(digest.cwd, protected) or _matches(digest.project, protected):
        return Verdict(KEEP, f"protected path ({digest.cwd or digest.project})", "protected")

    if digest.pending_prompts > 0:
        return Verdict(
            KEEP,
            f"{digest.pending_prompts} prompts queued but never processed",
            "queued",
        )

    if is_live_worktree(digest):
        return Verdict(KEEP, f"worktree still checked out at {digest.cwd}", "live-worktree")

    if _matches(digest.cwd, disposable):
        return Verdict(ARCHIVE, f"scratch working directory ({digest.cwd})", "disposable")

    if digest.user_turns < TRIVIAL_TURNS and not digest.tools:
        return Verdict(
            ARCHIVE,
            f"trivial session ({digest.user_turns} turns, no tool use)",
            "trivial",
        )

    return Verdict(ASK, "needs judgement", "ask")
