"""Command line entry point: plan, apply, restore, status, estimate, doctor."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import archive as archive_mod
from . import desktop
from . import rules
from .archive import Move
from .classify import classify_batch, classify_sync, estimate_tokens
from .digest import Digest, iter_digests

DEFAULT_PROJECTS = Path.home() / ".claude" / "projects"
DEFAULT_ARCHIVE = Path.home() / ".claude" / "projects-archive"
DEFAULT_PLAN = Path.home() / ".claude" / "session-curator-plan.json"
DEFAULT_DESKTOP_PLAN = Path.home() / ".claude" / "desktop-session-curator-plan.json"
DEFAULT_DAYS = 3


def _client():
    try:
        import anthropic
    except ImportError:
        sys.exit("anthropic SDK not installed: pip install 'session-curator[classify]'")
    return anthropic.Anthropic()


def _scan(projects_root: Path, days: int) -> tuple[list[tuple[Digest, rules.Verdict]], list[Digest]]:
    decided, ambiguous = [], []
    for digest in iter_digests(projects_root):
        verdict = rules.triage(digest, days=days)
        if verdict.decision == rules.ASK:
            ambiguous.append(digest)
        else:
            decided.append((digest, verdict))
    return decided, ambiguous


def cmd_plan(args) -> int:
    _warn_about_cleanup()
    projects_root = Path(args.projects)
    decided, ambiguous = _scan(projects_root, args.days)

    kept = sum(1 for _, v in decided if v.decision == rules.KEEP)
    print(
        f"scanned {len(decided) + len(ambiguous)} sessions: "
        f"{kept} kept by rule, {len(decided) - kept} archivable by rule, "
        f"{len(ambiguous)} need judgement"
    )

    verdicts = {d.path: v for d, v in decided}
    digests = {d.path: d for d, _ in decided}

    if ambiguous and not args.no_classify:
        client = _client()
        fn = classify_sync if args.sync else classify_batch
        print(f"classifying {len(ambiguous)} sessions with Claude Haiku...")
        results = fn(client, ambiguous)
        for digest in ambiguous:
            decision = results.get(digest.path)
            digests[digest.path] = digest
            if decision is None:
                verdicts[digest.path] = rules.Verdict(rules.KEEP, "no result; kept", "missing")
            else:
                verdicts[digest.path] = rules.Verdict(
                    decision.decision, decision.reason, f"haiku:{decision.confidence}"
                )
    elif ambiguous:
        for digest in ambiguous:
            digests[digest.path] = digest
            verdicts[digest.path] = rules.Verdict(rules.KEEP, "unclassified; kept", "skipped")

    now = datetime.now(timezone.utc).isoformat()
    moves = [
        Move(
            session_id=digests[path].session_id,
            project=digests[path].project,
            source=path,
            destination=str(
                archive_mod.destination_for(Path(path), projects_root, Path(args.archive))
            ),
            reason=verdict.reason,
            rule=verdict.rule,
            confidence=verdict.rule.split(":")[-1] if ":" in verdict.rule else "rule",
            archived_at=now,
            source_mtime=digests[path].mtime,
        )
        for path, verdict in verdicts.items()
        if verdict.decision == rules.ARCHIVE
    ]

    freed = sum(digests[m.source].size_bytes for m in moves)
    plan = {
        "created_at": now,
        "days": args.days,
        "projects_root": str(projects_root),
        "archive_root": args.archive,
        "total_scanned": len(verdicts),
        "to_archive": len(moves),
        "bytes_freed": freed,
        "moves": [m.to_dict() for m in moves],
        "kept": [
            {"session_id": digests[p].session_id, "project": digests[p].project,
             "reason": v.reason, "rule": v.rule}
            for p, v in verdicts.items()
            if v.decision == rules.KEEP
        ],
    }
    Path(args.out).write_text(json.dumps(plan, indent=2))
    print(f"\nplan: archive {len(moves)} sessions, freeing {freed / 1e9:.2f} GB")
    print(f"wrote {args.out}")
    print(f"review it, then: session-curator apply {args.out}")
    return 0


def _resumed_since_plan(move: Move, planned_at: float | None) -> bool:
    """True if the transcript was written to after the plan decided to archive it.

    A plan is a snapshot. Between plan and apply the user can resume a session,
    and archiving it then pulls a live transcript out from under the work. The
    recorded mtime is the exact fact the decision rested on, so any change to it
    means the decision no longer holds. Plans written before this field existed
    fall back to the time the plan itself was written.
    """
    try:
        mtime = Path(move.source).stat().st_mtime
    except OSError:
        return False
    if move.source_mtime is not None:
        return mtime > move.source_mtime
    return planned_at is not None and mtime > planned_at


def _planned_at(plan: dict) -> float | None:
    try:
        return datetime.fromisoformat(plan["created_at"]).timestamp()
    except (KeyError, TypeError, ValueError):
        return None


def cmd_apply(args) -> int:
    _warn_about_cleanup()
    plan = json.loads(Path(args.plan).read_text())
    planned_at = _planned_at(plan)
    moves, resumed = [], []
    for raw in plan["moves"]:
        move = Move(**raw)
        (resumed if _resumed_since_plan(move, planned_at) else moves).append(move)

    for move in resumed:
        print(f"skipping {move.project}/{move.session_id[:8]}: touched since the plan was written")
    if not moves:
        print("nothing to archive")
        return 0
    done = archive_mod.apply_moves(moves, Path(plan["archive_root"]), dry_run=args.dry_run)
    verb = "would archive" if args.dry_run else "archived"
    print(f"{verb} {len(done)} sessions to {plan['archive_root']}")
    if not args.dry_run:
        print("undo with: session-curator restore")
    return 0


def cmd_restore(args) -> int:
    restored = archive_mod.restore(Path(args.archive), args.session, dry_run=args.dry_run)
    verb = "would restore" if args.dry_run else "restored"
    print(f"{verb} {len(restored)} sessions")
    for move in restored[:20]:
        print(f"  {move.project}/{move.session_id[:8]}  {move.reason}")
    return 0


def _tally(root: Path) -> tuple[int, int]:
    """(session count, bytes) — a session's size includes its subagent transcripts."""
    sessions, total = 0, 0
    for path in root.glob("*/*.jsonl"):
        if "memory" in path.parts[len(root.parts):-1]:
            continue
        sessions += 1
        total += path.stat().st_size
        sidecar = path.with_suffix("")
        if sidecar.is_dir():
            total += sum(c.stat().st_size for c in sidecar.rglob("*.jsonl"))
    return sessions, total


def cmd_status(args) -> int:
    projects_root, archive_root = Path(args.projects), Path(args.archive)
    live = list(projects_root.glob("*/*.jsonl"))
    n_live, live_bytes = _tally(projects_root)
    print(f"live:     {n_live:>5} sessions  {live_bytes / 1e9:.2f} GB  {projects_root}")
    if archive_root.exists():
        n_arch, arch_bytes = _tally(archive_root)
        print(f"archived: {n_arch:>5} sessions  {arch_bytes / 1e9:.2f} GB  {archive_root}")
    else:
        print("archived:     0 sessions  (nothing archived yet)")

    now = time.time()
    for days in (1, 3, 7, 30):
        n = sum(1 for p in live if (now - p.stat().st_mtime) / 86400 > days)
        print(f"  older than {days:>2}d: {n}")
    return 0


def cmd_estimate(args) -> int:
    _, ambiguous = _scan(Path(args.projects), args.days)
    if not ambiguous:
        print("no sessions need classification")
        return 0
    est = estimate_tokens(_client(), ambiguous)
    print(f"{est['sessions']} sessions need classification")
    print(f"  ~{est['input_tokens']:,} input + ~{est['output_tokens']:,} output tokens")
    print(f"  ~${est['usd_batch']:.2f} via the Batch API (half price)")
    return 0


def _check_cleanup() -> tuple[int | None, list[str]]:
    """The configured cleanupPeriodDays, and the lines to print if it races this tool."""
    settings = Path.home() / ".claude" / "settings.json"
    period = None
    if settings.exists():
        try:
            period = json.loads(settings.read_text()).get("cleanupPeriodDays")
        except json.JSONDecodeError:
            return None, [f"! could not parse {settings}"]

    if period is None:
        return None, [
            "! cleanupPeriodDays is unset, so Claude Code DELETES transcripts after 30 days.",
            "  That deletes sessions this tool would have kept. Set it high:",
            '    "cleanupPeriodDays": 3650',
        ]
    if period < 365:
        return period, [
            f"! cleanupPeriodDays is {period} — the built-in cleanup deletes transcripts",
            "  older than that, including ones this tool classified as keep. Set it high:",
            '    "cleanupPeriodDays": 3650',
        ]
    return period, []


def _warn_about_cleanup() -> None:
    """Print the doctor warning, so plan and apply do not need a separate doctor run."""
    for line in _check_cleanup()[1]:
        print(line)


def cmd_doctor(args) -> int:
    """Check that the built-in cleanup will not race this tool."""
    period, warning = _check_cleanup()
    for line in warning:
        print(line)
    if warning:
        return 1
    print(f"ok: cleanupPeriodDays is {period}; the built-in deleter will not race this tool")
    return 0


def cmd_desktop_plan(args) -> int:
    sessions = desktop.load_store(
        Path(args.store), Path(args.transcripts)
    )
    plan = desktop.build_plan(sessions, min_idle_days=args.days)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(plan, indent=2) + "\n")
    print(
        f"scanned {plan['total_scanned']} desktop sessions: "
        f"{len(plan['kept'])} kept, {plan['to_archive']} archive targets"
    )
    print(f"wrote {out}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="session-curator", description=__doc__)
    parser.add_argument("--projects", default=str(DEFAULT_PROJECTS))
    parser.add_argument("--archive", default=str(DEFAULT_ARCHIVE))
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("plan", help="scan and write a reviewable plan (changes nothing)")
    p.add_argument("--days", type=int, default=DEFAULT_DAYS)
    p.add_argument("--out", default=str(DEFAULT_PLAN))
    p.add_argument("--sync", action="store_true", help="one request per session instead of a batch")
    p.add_argument("--no-classify", action="store_true", help="rails only; keep the ambiguous")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("apply", help="execute a plan")
    p.add_argument("plan", nargs="?", default=str(DEFAULT_PLAN))
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("restore", help="move archived sessions back")
    p.add_argument("--session", help="restore one session id prefix (default: all)")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("status", help="counts and disk usage")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("estimate", help="token and dollar cost of the classification pass")
    p.add_argument("--days", type=int, default=DEFAULT_DAYS)
    p.set_defaults(func=cmd_estimate)

    p = sub.add_parser("doctor", help="check the built-in cleanup will not delete kept sessions")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser(
        "desktop-plan",
        help="write a reviewable plan for stale Claude desktop sessions",
    )
    p.add_argument("--days", type=float, default=float(DEFAULT_DAYS))
    p.add_argument("--store", default=str(desktop.STORE))
    p.add_argument("--transcripts", default=str(desktop.PROJECTS))
    p.add_argument("--out", default=str(DEFAULT_DESKTOP_PLAN))
    p.set_defaults(func=cmd_desktop_plan)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
