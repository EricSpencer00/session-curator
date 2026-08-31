"""Move transcripts out of the way, and put them back.

Nothing here deletes. Archiving is a rename into a parallel tree, recorded in a
manifest so every move can be undone.
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, asdict
from pathlib import Path

MANIFEST_NAME = "manifest.jsonl"


@dataclass
class Move:
    session_id: str
    project: str
    source: str
    destination: str
    reason: str
    rule: str
    confidence: str
    archived_at: str
    source_mtime: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def destination_for(source: Path, projects_root: Path, archive_root: Path) -> Path:
    return archive_root / source.relative_to(projects_root)


def touched_since_plan(move: Move, planned_at: float | None) -> bool:
    """True if the transcript changed after the plan recorded it.

    A plan is a snapshot. A session that was idle when the plan was written can
    resume before it is applied, and archiving it then pulls the transcript out
    from under live work. `planned_at` is the fallback baseline for plans
    written before moves carried an mtime.
    """
    baseline = move.source_mtime or planned_at
    if not baseline:
        return False
    try:
        return Path(move.source).stat().st_mtime > baseline
    except OSError:
        return False


def apply_moves(moves: list[Move], archive_root: Path, dry_run: bool = False) -> list[Move]:
    """Rename each source into the archive tree, recording it in the manifest.

    A session's subagent transcripts live in a sibling directory named after
    the session id. They move with the transcript — splitting them would leave
    orphaned children that no longer belong to anything.
    """
    archive_root.mkdir(parents=True, exist_ok=True)
    done: list[Move] = []
    for move in moves:
        source, dest = Path(move.source), Path(move.destination)
        if not source.exists():
            continue
        if dry_run:
            done.append(move)
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest = dest.with_suffix(f".{int(time.time())}.jsonl")
            move.destination = str(dest)
        shutil.move(str(source), str(dest))

        sidecar = source.with_suffix("")
        if sidecar.is_dir():
            sidecar_dest = dest.with_suffix("")
            shutil.move(str(sidecar), str(sidecar_dest))
        done.append(move)

    if done and not dry_run:
        with (archive_root / MANIFEST_NAME).open("a") as fh:
            for move in done:
                fh.write(json.dumps(move.to_dict()) + "\n")
    return done


def read_manifest(archive_root: Path) -> list[Move]:
    path = archive_root / MANIFEST_NAME
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        if line.strip():
            out.append(Move(**json.loads(line)))
    return out


def restore(archive_root: Path, session_id: str | None = None, dry_run: bool = False) -> list[Move]:
    """Move archived transcripts back to where they came from."""
    entries = read_manifest(archive_root)
    if session_id:
        entries = [m for m in entries if m.session_id.startswith(session_id)]

    restored = []
    for move in entries:
        dest, source = Path(move.destination), Path(move.source)
        if not dest.exists():
            continue
        if not dry_run:
            source.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dest), str(source))
            sidecar = dest.with_suffix("")
            if sidecar.is_dir():
                shutil.move(str(sidecar), str(source.with_suffix("")))
        restored.append(move)

    if restored and not dry_run:
        remaining = [m for m in entries if m not in restored]
        path = archive_root / MANIFEST_NAME
        with path.open("w") as fh:
            for move in remaining:
                fh.write(json.dumps(move.to_dict()) + "\n")
    return restored
