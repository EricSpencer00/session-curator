"""Move transcripts out of the way, and put them back.

Nothing here deletes. Archiving is a rename into a parallel tree, recorded in a
manifest so every move can be undone.
"""

from __future__ import annotations

import json
import os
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
    source_mtime: float | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def destination_for(source: Path, projects_root: Path, archive_root: Path) -> Path:
    return archive_root / source.relative_to(projects_root)


def apply_moves(moves: list[Move], archive_root: Path, dry_run: bool = False) -> list[Move]:
    """Rename each source into the archive tree, recording it in the manifest.

    A session's subagent transcripts live in a sibling directory named after
    the session id. They move with the transcript — splitting them would leave
    orphaned children that no longer belong to anything.
    """
    archive_root.mkdir(parents=True, exist_ok=True)
    if dry_run:
        return [move for move in moves if Path(move.source).exists()]

    done: list[Move] = []
    # Record each move in the manifest before the next one starts. A kill in
    # the middle of the loop then leaves every archived file restorable.
    with (archive_root / MANIFEST_NAME).open("a") as fh:
        for move in moves:
            source, dest = Path(move.source), Path(move.destination)
            if not source.exists():
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                dest = dest.with_suffix(f".{int(time.time())}.jsonl")
                move.destination = str(dest)
            shutil.move(str(source), str(dest))
            fh.write(json.dumps(move.to_dict()) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

            sidecar = source.with_suffix("")
            if sidecar.is_dir():
                sidecar_dest = dest.with_suffix("")
                shutil.move(str(sidecar), str(sidecar_dest))
            done.append(move)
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
    wanted = entries
    if session_id:
        wanted = [m for m in entries if m.session_id.startswith(session_id)]

    restored = []
    for move in wanted:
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
        remaining = [m for m in entries if m not in restored]  # every entry, not just the wanted ones
        write_manifest(archive_root, remaining)
    return restored


def write_manifest(archive_root: Path, entries: list[Move]) -> None:
    """Replace the manifest with these entries, in one step.

    The new manifest goes to a temp file in the same directory, then renames
    over the old one. A kill at any point leaves either the old manifest or the
    new one — never a truncated file.
    """
    path = archive_root / MANIFEST_NAME
    tmp = path.with_suffix(".jsonl.tmp")
    with tmp.open("w") as fh:
        for move in entries:
            fh.write(json.dumps(move.to_dict()) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)
