---
name: archive-stale-sessions
description: Archive every Claude desktop session idle more than 3 days
---

Archive every Claude desktop session that has been idle for more than 3 days. Work autonomously and do not ask the user anything.

STEP 1 — get the session list.
Call `mcp__ccd_session_mgmt__list_sessions` with `limit: 1000`. The result is usually too large to read inline and gets written to a file instead; the error message names that path. Do NOT read the file into context. Use Bash + python3 to parse it. If the result did come back inline, write it to a temp file first and parse it the same way.

Each entry has: sessionId, title, cwd, isArchived, isRunning, lastActivityAt (ISO 8601), and sometimes branch/prNumber/prState.

STEP 2 — select targets with a python3 script.
A session is a target when ALL of these hold:
  - isArchived is false
  - isRunning is false
  - lastActivityAt is more than 3 days (259200 seconds) before now
Print the target sessionIds, one per line, plus a count.

STEP 3 — apply the worktree guard (this is the only exception to the 3-day rule).
Archiving a session deletes its git worktree, which is destructive and not reversible. For any target whose `cwd` contains `/.claude/worktrees/`, check with Bash:
    git -C "<cwd>" status --porcelain              # uncommitted changes?
    git -C "<cwd>" log --oneline HEAD --not --remotes   # unpushed commits?
Use exactly that second form. `--branches` instead of `HEAD` walks every local branch in the repo, so one unpushed branch anywhere would pin every worktree sharing it; the `HEAD` form also handles a detached HEAD, which is how most agent worktrees are left.
If the directory still exists AND has either uncommitted changes or unpushed commits, DROP it from the target list and note it. If the directory is missing, or is clean with nothing unpushed, keep it as a target. Non-worktree sessions need no git check at all — archiving those touches nothing on disk.

STEP 4 — archive.
Call `mcp__ccd_session_mgmt__archive_session` once per remaining target, with `reason: "idle >3 days (auto)"`. Batch roughly 50 calls into a single assistant message so this finishes in a few rounds — do NOT issue them one message at a time, and do not stop to summarize between batches. Both session-mgmt tools are already allow-listed in ~/.claude/settings.json, so no permission prompts should appear.

STEP 5 — report, in at most four lines.
State how many sessions were archived, and name any worktree sessions the guard skipped along with why. If nothing was eligible, say "No sessions older than 3 days." and nothing else.

Notes:
  - Archiving is reversible: archived sessions stay reopenable from the Archived list in the app. Do not hesitate over a borderline session — age is the rule.
  - The session running this task is excluded from list_sessions automatically, so there is no risk of archiving yourself.
  - Never delete a transcript, a worktree, or any file. Archiving only.