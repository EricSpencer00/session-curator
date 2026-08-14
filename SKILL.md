---
name: session-cleanup
description: Archive stale Claude Code session transcripts while keeping in-flight work. Use when the user wants to clean up old sessions, shrink ~/.claude/projects, clear the session sidebar, free disk from transcripts, or asks about cleanupPeriodDays. Also use before any change to transcript retention, since the built-in cleanup deletes rather than archives.
---

# Session cleanup

Retire old Claude Code sessions without losing ones that are still resumable.

## The rule that matters

**Never delete a transcript, and never let `cleanupPeriodDays` do the retiring.** That
setting deletes on a timer with no idea which sessions hold live work. Archiving is a
move: reversible, recorded in a manifest, restorable per session.

If the user asks to set `cleanupPeriodDays` to a low number, say what it actually does —
delete — and offer this workflow instead. If they reaffirm, do it, but set the archiver
up first so nothing is lost in the meantime.

## Workflow

Run from the repo (`~/GitHub/session-curator`) or after `uv pip install -e '.[classify]'`.

1. **`session-curator doctor`** — fails if `cleanupPeriodDays` would delete sessions the
   archiver classified as keep. Fix it before anything else: set `"cleanupPeriodDays":
   3650` in `~/.claude/settings.json`.
2. **`session-curator status`** — current session count, disk usage, age breakdown.
3. **`session-curator estimate --days N`** — token and dollar cost of the classification
   pass, counted against a live sample rather than guessed.
4. **`session-curator plan --days N`** — scans, applies the deterministic rules, sends
   only the ambiguous remainder to Claude Haiku, writes a plan. **Moves nothing.**
5. **Show the user the plan before applying it.** Report the count, the disk it frees,
   and the keep/archive breakdown by rule. Never run `apply` in the same breath as
   `plan` — the review step is the safety mechanism.
6. **`session-curator apply`** — executes it. `--dry-run` first if the user is unsure.
7. **`session-curator restore`** — undoes everything, or `--session <id-prefix>` for one.

Without API credentials, `plan --no-classify` runs the rules alone and keeps everything
they cannot decide. That is a safe partial result, not a failure.

## Choosing a threshold

`--days` sets when a session stops being automatically recent. It is a floor, not a
verdict: everything past it is still examined by the rules and the classifier. 3 is a
reasonable default for a busy machine; 7 is gentler.

## Protected paths

`session_curator/rules.py` holds a list of path globs that are never archived at any age.
These are long-running iterative investigations whose context cannot be rebuilt by
re-explaining the problem — ML training loops, proof search, benchmark campaigns. Add to
it when the user names a project like that. Protected paths never reach the classifier,
so no model error can touch them.

## Reporting results

Give the user the breakdown by rule, not just a total — "167 kept as protected, 51 as
recent, 9 with queued prompts" tells them whether the rules are tuned right. If one rule
dominates, say so; it usually means a glob is too broad or a signal is misfiring.

State the disk freed honestly. Archiving many small sessions frees very little; the space
is in a few large ones.
