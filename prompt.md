# Build specification

Everything needed to rebuild this tool from scratch, without reading its source.

Hand this file to a fresh agent and you should get an equivalent tool. Every factual
claim about the on-disk format comes with the command that verifies it — re-derive them
rather than taking this document's word for it, since the format is undocumented and can
change between Claude Code releases.

---

## 1. What to build

A CLI that retires stale Claude Code session transcripts from `~/.claude/projects/` while
keeping sessions that are still resumable.

Claude Code writes a transcript per session and never cleans up except through
`cleanupPeriodDays`, which **deletes** everything past a fixed age. That is the wrong
instrument. Some old sessions are accumulated state — an agent that spent days iterating
on a training run holds the dead ends already ruled out and the parameters already tried,
none of which can be recreated by re-explaining the task to a fresh session. Age does not
distinguish those from a finished one-off.

The tool separates them, archives rather than deletes, and can put anything back.

### Non-negotiable invariants

1. **Nothing is ever deleted.** Archiving is a move into a parallel tree, recorded in a
   manifest, reversible per session.
2. **A model never decides anything a rule can decide.** Deterministic checks run first;
   the classifier sees only what they could not settle.
3. **Ambiguity resolves toward keeping.** A wrong archive loses a thread someone would
   have resumed; a wrong keep costs disk. These are not symmetric — the classifier
   prompt, the failure paths, and the defaults must all lean the same way.
4. **Planning and applying are separate commands.** Producing a plan must never move a
   file. The human review between them is the safety mechanism.
5. **The built-in deleter must be neutralized first.** See §7.

---

## 2. The on-disk format (verify these)

This is the part a rebuild gets wrong. All four findings below were bugs first.

### 2.1 A session is a transcript *plus* a sidecar directory

```
~/.claude/projects/
  <project-slug>/
    <session-uuid>.jsonl          ← the session
    <session-uuid>/subagents/     ← its subagent transcripts
      agent-<id>.jsonl
    memory/                        ← NOT session data
      MEMORY.md
```

`<project-slug>` is the session's working directory with `/` replaced by `-`
(`/Users/eric/GitHub/foo` → `-Users-eric-GitHub-foo`).

**Only top-level `<project>/<id>.jsonl` files are sessions.** The files under
`<id>/subagents/` are subagent transcripts belonging to that session — they are not
sessions in their own right and must be archived and restored *with* their parent.
Splitting them leaves orphaned children belonging to nothing.

Verify the nesting is real, and how badly a naive glob miscounts:

```bash
cd ~/.claude/projects
find . -name '*.jsonl' | awk -F/ '{print NF-1}' | sort | uniq -c
```

On the machine this was built against: 410 files at depth 2 (sessions) and 1279 at depth
4 (subagents). A tool that treats every `.jsonl` as a session over-counts by 4x.

### 2.2 `<project>/memory/` is the persistent memory store

It holds Markdown, not transcripts, and must never be walked, moved, or counted:

```bash
find ~/.claude/projects -path '*/memory/*' -name '*.jsonl' | wc -l   # → 0
ls ~/.claude/projects/-Users-eric/memory/ | head
```

Exclude it explicitly rather than relying on the extension filter.

### 2.3 Transcript records

JSON Lines, one record per line, appended as the session runs. Enumerate the shape
yourself:

```bash
F=$(ls ~/.claude/projects/*/*.jsonl | head -1)
python3 -c "
import json,collections,sys
t=collections.Counter(); k=collections.Counter()
for line in open('$F'):
    try: d=json.loads(line)
    except: continue
    t[d.get('type')]+=1
    for key in d: k[key]+=1
print(dict(t)); print(dict(k))"
```

The record types that matter:

| `type` | Carries | Use |
|---|---|---|
| `user` | `message.content` (string, or blocks with `type: "text"`), `isSidechain` | first prompt, turn count |
| `assistant` | `message.content` blocks incl. `type: "tool_use"` with `name` | turn count, tools used |
| `custom-title` | `customTitle` | human-readable session title |
| `last-prompt` | `lastPrompt`, `leafUuid` | the resume point — the strongest single signal |
| `queue-operation` | `operation`, `content` | see §2.4 |
| `system` | `subtype`, `hookErrors`, `stopReason` | error detection |

Fields appearing on many record types: `cwd`, `gitBranch`, `sessionId`, `timestamp`,
`uuid`, `parentUuid`, `isSidechain`, `version`.

`custom-title` and `last-prompt` are **rewritten repeatedly** through the file (dozens of
copies in a long session), so the last occurrence is the current value. This is what makes
a bounded tail read sufficient for them.

### 2.4 `queue-operation` is a ledger, not a count

The prompt queue appends one record per operation:

- `enqueue` — a prompt was typed and queued
- `dequeue` — it was processed
- `remove` — it was cancelled

**Pending work is `enqueue − dequeue − remove`, floored at zero.** A raw `enqueue` count
is high in *every* busy session, finished or not. Counting raw enqueues flagged 187 of
410 sessions as "unfinished" on the machine this was built against; the balance flagged 9.

```bash
python3 -c "
import json,collections
ops=collections.Counter()
for line in open('$F'):
    try: d=json.loads(line)
    except: continue
    if d.get('type')=='queue-operation': ops[d.get('operation')]+=1
print(ops)"
```

Because the balance depends on every record, **this one field requires a full-file scan** —
a head/tail sample counts a biased subset and produces nonsense. Prefilter lines with a
substring test before parsing so the scan stays I/O-bound.

### 2.5 Transcripts are large

Hundreds of megabytes per project directory is normal (294 MB for one, 1.9 GB total).
Do not parse whole files except for §2.4. Read a bounded slice from each end — the head
for the first prompt, the tail for the current title and last prompt.

---

## 3. The digest

For each session, produce a small record — target ~1 KB — carrying:

- identity: session id, path, project slug, mtime, total size *including the sidecar*
- content: title, first prompt, last prompt (truncate each to ~400 chars)
- context: `cwd`, `gitBranch`
- shape: user turns, assistant turns, subagent count, distinct tool names, error flag
- `pending_prompts` (§2.4)

The digest is the classifier's entire input. Transcripts are never sent to a model.

Parsing must survive truncated and malformed lines — transcripts of killed sessions end
mid-write. Skip unparseable lines; never abort a scan over one.

---

## 4. Deterministic rules

Run before any model call. Each returns keep, archive, or defer-to-classifier.

| Condition | Result | Rationale |
|---|---|---|
| mtime within `--days` | **keep** | possibly still open |
| `cwd` or project matches a protected glob | **keep** | irreplaceable context; see below |
| `pending_prompts > 0` | **keep** | prompts typed, never processed |
| project contains `--claude-worktrees-` and `cwd` still exists on disk | **keep** | Claude Code removes the worktree when work is merged, so a surviving directory means it never wrapped up |
| `cwd` under `/tmp` or `/private/tmp` | **archive** | scratch by construction |
| fewer than 3 user turns and no tool use | **archive** | trivial one-off |
| otherwise | **defer** | genuine judgment call |

Order matters: keeps are evaluated before archives so a protected path is never archived
for being trivial.

**Protected globs** are a user-editable list of paths that are never archived at any age —
long-running iterative investigations (ML training, proof search, benchmark campaigns).
Because they are checked before the classifier, no model error can reach them. This is the
main safety property of the design; do not reorder it.

---

## 5. The classifier

Only deferred sessions reach it.

- **Model:** `claude-haiku-4-5`. Judgment is simple; volume is the cost driver.
- **Transport:** the Batch API (`messages.batches.create`) — half price, and the job has
  no latency requirement. Key results by `custom_id`; results return in arbitrary order.
  Offer a synchronous path for small runs and testing.
- **Output:** structured outputs (`output_config.format` with a `json_schema`) returning
  `{decision: keep|archive, reason: string, confidence: low|medium|high}`. Do not parse
  free text.
- **`max_tokens`:** ~256. The schema caps output at a sentence or two.
- **No thinking, no `effort`** — Haiku 4.5 rejects `effort`, and classification does not
  need reasoning tokens.

The system prompt must define the distinction in terms of *resumability*, not age or
importance:

- **Keep** — still iterating when it stopped; the accumulated context (dead ends ruled
  out, hard-won understanding of a specific failure) is the valuable part; an explicit
  unfinished intent in the last prompt; ended mid-flight (interrupted, blocked, erroring,
  awaiting a decision).
- **Archive** — reached its goal and stopped; a one-off question or small edit;
  abandoned rather than paused; superseded elsewhere.

State the asymmetry explicitly in the prompt, and instruct it to judge only from the
digest without assuming work continued past the last prompt.

**Every failure path defaults to keep.** A failed batch request, a missing result, an
unparseable response, absent credentials — all keep. Never let an error archive something.

Provide a cost estimator that calls `messages.count_tokens` on a real sample and
extrapolates. Never estimate tokens with `tiktoken` or a characters/4 rule.

---

## 6. Commands

| Command | Behavior |
|---|---|
| `doctor` | Fail if `cleanupPeriodDays` would delete kept sessions (§7) |
| `status` | Session count, disk usage, age breakdown; size includes sidecars |
| `estimate` | Token and dollar cost of the classification pass |
| `plan` | Scan → rules → classify the remainder → write a plan file. **Moves nothing.** |
| `apply` | Execute a plan. Support `--dry-run` |
| `restore` | Reverse archived moves, all or by session-id prefix |

`plan` needs a `--no-classify` mode that runs rules alone and keeps everything they
cannot decide — a valid partial result when credentials are unavailable.

The plan file must record, for every session, the decision, the reason, and which rule or
model produced it — including the keeps. A plan that only lists what will be archived
cannot be reviewed, because the interesting question is what got spared and why.

Archiving writes a manifest (append-only JSON Lines) with source, destination, reason, and
timestamp. `restore` reads it, moves files back, and rewrites it. Handle destination
collisions without overwriting.

---

## 7. The `cleanupPeriodDays` interaction

`cleanupPeriodDays` in `~/.claude/settings.json` makes Claude Code **delete** transcripts
older than N days (default 30 when unset). It has no idea which sessions this tool
classified as keep.

Running both means the deleter wins a race against the archiver. Setting it to a *low*
value to "clean up more aggressively" is precisely backwards — it destroys the sessions
the classifier exists to spare. The correct configuration is to disable it in practice:

```json
{ "cleanupPeriodDays": 3650 }
```

`doctor` must check this and exit non-zero when unset or below roughly a year. `plan` and
`apply` must print the same warning, because a user who never runs `doctor` gets no other
notice before the deleter races the archiver.

---

## 8. Tests

The traps worth pinning, each of which was a real bug:

- Digest parsing survives truncated and non-JSON lines.
- `pending_prompts` nets out to zero for enqueue/dequeue/remove, and is computed
  correctly when the operations sit **farther apart than the head/tail sampling window** —
  the test needs >1000 filler records between them, or it passes against a broken
  implementation.
- Subagent directories move with their session on archive *and* on restore.
- `<project>/memory/` is never enumerated as a session.
- A live worktree is kept; a worktree whose directory is gone is not kept *by that rule*.
- `--no-classify` archives nothing that the rules deferred.
- `--dry-run` moves nothing.
- `restore --session <prefix>` restores exactly one session.
- Full plan → apply → restore round trip returns the tree to its original state.
- `doctor` fails on a low `cleanupPeriodDays` and passes on a high one.
- `plan` and `apply` warn on a low `cleanupPeriodDays` and stay quiet on a high one.

Test the command layer, not just the rule functions. A green rules suite is not evidence
the tool works — every bug found while building this was in the layer between the rules
and the filesystem.

---

## 9. Verifying a rebuild

Against a real `~/.claude/projects`:

1. `status` session count matches `ls ~/.claude/projects/*/*.jsonl | wc -l`, and its byte
   total is close to `du -sh ~/.claude/projects` (the gap is `memory/`, not transcripts).
   Reporting only top-level transcripts understates it by roughly half.
2. `plan --no-classify` completes in seconds, not minutes. Slower means whole files are
   being parsed.
3. The keep breakdown by rule is plausible. If one rule accounts for most sessions, it is
   misfiring — that is exactly how the §2.4 ledger bug surfaced.
4. `apply` then `restore` leaves the tree byte-identical, sidecars included.
