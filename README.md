# session-curator

Archives stale Claude Code sessions and keeps the ones still in flight.

Claude Code keeps every session transcript in `~/.claude/projects/`. They accumulate,
the sidebar fills up, and the built-in cleanup answers this by **deleting** anything
older than `cleanupPeriodDays` (30 by default). That is the wrong instrument: some old
sessions are resumable state. An agent that spent three days iterating on a training run
holds context — the dead ends already ruled out, the parameters already tried — that
cannot be recreated by re-explaining the problem to a fresh session.

This tool separates the two. Sessions move to `~/.claude/projects-archive/`, never to the
trash, and a manifest records every move so any of them can come back.

Don't want to trust this code? [`prompt.md`](prompt.md) is the full build specification —
requirements, the undocumented on-disk format with commands to verify each claim, the
decision rules, and the traps that were bugs first. Hand it to a fresh agent and rebuild
the tool yourself.

## Desktop sessions

The desktop app keeps a second, separate session list, and archiving transcripts does not
touch it. `session_curator.desktop` triages that store: it reads one JSON per session,
joins each to its transcript, and reports why a session should be kept — an unanswered
message, a turn that ends by asking the user something, edited files still showing in
`git status`, or a live worktree holding work. Sessions with no reason to keep are the
target list.

It decides but does not act. Writing `isArchived` in those files does nothing while the
app is running, so archiving goes through the app's own `archive_session` tool.
[`docs/desktop-sessions.md`](docs/desktop-sessions.md) covers the store layout and that
trap; [`scheduled-tasks/archive-stale-sessions.md`](scheduled-tasks/archive-stale-sessions.md)
is a daily task that applies the age rule on its own.

For a reviewable, read-only target list from the command line, run:

```bash
session-curator desktop-plan --days 3 --out ~/.claude/desktop-session-curator-plan.json
```

The plan records each archive target and every reason a session was kept. It never edits
the desktop store or transcripts; use the app's `archive_session` tool for the target
`session_id` values after reviewing the plan.

## How a session gets decided

Deterministic rules run first. They are cheap, they are auditable, and they settle most
sessions without a model in the loop:

| Rule | Decision |
|---|---|
| Touched within the threshold | keep |
| Working directory matches a protected path | keep |
| Prompts queued but never processed | keep |
| Worktree still checked out on disk | keep |
| Scratch working directory (`/tmp`, `/private/tmp`) | archive |
| Under 3 turns and no tool use | archive |

Whatever is left is genuinely ambiguous, and only that remainder goes to Claude Haiku
4.5 — as a ~1KB digest (title, first and last prompt, branch, tool names, turn counts),
never the transcript. The classifier answers keep or archive with a reason and a
confidence, through the Batch API at half price.

The ordering is the point. Protected paths never reach the model, so a misclassification
cannot touch them. And the classifier is told to prefer keeping when evidence is
ambiguous, because a wrong archive costs a thread someone would have resumed while a
wrong keep costs disk.

## Use

```bash
uv pip install -e '.[classify]'
session-curator doctor        # check the built-in deleter will not race this tool
session-curator status        # what is on disk now
session-curator estimate      # token and dollar cost of the classification pass
session-curator plan --days 3 # writes a reviewable plan, changes nothing
session-curator apply         # execute the plan
session-curator restore       # undo, all of it or one session
```

`plan` never moves a file. Read the plan, then apply it.

Without credentials, `--no-classify` runs the rules alone and keeps everything they
cannot decide.

## Turn off the built-in deleter first

`cleanupPeriodDays` deletes transcripts on a timer, and it does not know which sessions
this tool classified as keep. Running both means the dumb deleter wins a race against the
smart archiver. Set it high in `~/.claude/settings.json` so this tool is the only thing
retiring sessions:

```json
{ "cleanupPeriodDays": 3650 }
```

`session-curator doctor` checks this and fails if the two would collide. `plan` and
`apply` print the same warning, so you see it without running `doctor`.

## What a session actually is

One session is a top-level `~/.claude/projects/<project>/<id>.jsonl` **plus** its sibling
`<id>/` directory of subagent transcripts. Those move together — splitting them leaves
orphaned children belonging to nothing. `<project>/memory/` is the persistent memory
store, not session data, and is never touched.

Transcripts run to hundreds of megabytes, so digests are built from a bounded slice of
each end of the file. One field needs the whole file: the queue is a ledger, where
`enqueue` adds and `dequeue`/`remove` subtract, so only the net balance means anything —
a raw enqueue count is high in every busy session, finished or not. That scan prefilters
on a substring and parses only the lines that match.

## Cost

The classifier reads digests, not transcripts. A few hundred ambiguous sessions is a
few hundred thousand input tokens — cents at Haiku pricing, halved again by the Batch
API. Run `session-curator estimate` for the real figure against your own sessions; it
counts tokens on a live sample rather than guessing.

## Tests

```bash
uv pip install -e '.[dev]' && pytest
```

The suite covers the digest parser against malformed input, each rule, the queue ledger,
and the full plan → apply → restore round trip including subagent directories.
