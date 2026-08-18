# Desktop sessions

The desktop app keeps its own session list, separate from the transcripts in
`~/.claude/projects/` that the rest of this tool curates. Cleaning up one leaves the other
untouched, so the sidebar can stay full of hundreds of entries after an archive run.

## Where it lives

```
~/Library/Application Support/Claude/claude-code-sessions/<workspace>/<profile>/local_<uuid>.json
```

One small JSON per session. The fields that matter:

| Field | Meaning |
|---|---|
| `sessionId` | `local_<uuid>`, the id the app's session tools take |
| `cliSessionId` | join key to `~/.claude/projects/<encoded-cwd>/<cliSessionId>.jsonl` |
| `cwd` | working directory the session ran in |
| `isArchived` | what the sidebar reads |
| `completedTurns` | turn count, useful as a triage signal |

## Writing `isArchived` directly does not work

The running app serves its session list from memory. Setting `isArchived: true` in these
files changes nothing until a restart, and the app can overwrite the edit from its cached
copy in the meantime. The `archive_session` tool is the only path that takes effect
immediately; it writes the same field.

That tool archives one session per call, which reads as a reason to avoid it in bulk. It
is not — many calls fit in a single assistant message, so a few hundred sessions clear in
about five rounds. What actually slows a bulk run is the per-call permission prompt, so
allow-list the tool first:

```json
{ "permissions": { "allow": ["mcp__ccd_session_mgmt__archive_session"] } }
```

## Sessions whose transcript is already gone

`cleanupPeriodDays` deletes transcripts on its own timer, default 30 days, and it does not
touch this store. Every session older than that threshold is left as an entry pointing at
a `.jsonl` that no longer exists — an empty shell that cannot be resumed and holds nothing
to lose. These are the safest possible archive candidates, and on a busy machine they are
often a third of the list.

## What makes a session unsafe to archive

Archiving is reversible: the session stays reopenable from the Archived list. One thing is
not reversible, and it is the only case worth a guard.

**Worktrees.** Archiving a session whose `cwd` is under `.claude/worktrees/` cleans up that
worktree. Uncommitted changes and unpushed commits inside it are gone. Check both before
archiving one, and skip it if either is present.

Scope the unpushed check to the worktree's own HEAD:

```sh
git -C "$wt" log --oneline HEAD --not --remotes
```

`git log --branches --not --remotes` looks equivalent and is not: `--branches` walks every
local branch in the repository, so a single unpushed branch anywhere pins every worktree
that shares the repo. The `HEAD` form also handles a detached HEAD, which is how most
agent worktrees are left.

Everything else is a matter of convenience rather than safety, and `triage` reports it so a
run can decide how conservative to be:

- The last message is the user's, with no reply — an unanswered prompt.
- The last assistant turn ends by asking something, so the session is waiting on an answer.
- Files the session edited still show up in `git status` for its repo, meaning its work was
  never committed. Compare the session's own edited paths, not the repo's dirty state as a
  whole: one unrelated dirty file should not pin every session that ever ran in that repo.
