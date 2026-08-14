"""Ask Claude Haiku whether an ambiguous session is still live work.

Only sessions the deterministic rails could not decide reach this module, and
they arrive as ~1KB digests rather than transcripts. Runs through the Batch API
by default, which is half price and well suited to a job with no latency
requirement.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Iterable

from .digest import Digest

MODEL = "claude-haiku-4-5"
MAX_TOKENS = 256

SYSTEM = """You triage archived-or-kept decisions for a developer's local Claude Code \
session transcripts. Each transcript is a past coding session. The developer wants old \
sessions out of the way, but some sessions are resumable state that cannot be recreated.

Answer ARCHIVE or KEEP for the session described.

KEEP when the session is work someone would need to pick up again from where it stopped:
- an investigation that was still iterating when it stopped (tuning, training, \
benchmarking, debugging a problem across many attempts)
- work whose accumulated context is the valuable part — a long chain of findings, dead \
ends already ruled out, or hard-won understanding of a specific failure
- an explicit unfinished intent in the last prompt ("next, do X", "now try Y")
- a task that ended mid-flight: interrupted, blocked, erroring, or awaiting a decision

ARCHIVE when the session is finished business:
- a task that reached its goal and stopped
- a one-off question, lookup, or small edit
- exploration that was abandoned rather than paused, with nothing to resume
- work that was clearly superseded or redone elsewhere

The cost of a wrong ARCHIVE is much higher than a wrong KEEP: archiving loses a thread \
someone would have resumed, while keeping something costs only disk. When the evidence \
is genuinely ambiguous, answer KEEP.

Judge only from the digest. Do not assume work continued after the last prompt."""

SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["keep", "archive"]},
        "reason": {
            "type": "string",
            "description": "One short sentence, citing what in the digest decided it.",
        },
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["decision", "reason", "confidence"],
    "additionalProperties": False,
}


@dataclass
class Decision:
    decision: str
    reason: str
    confidence: str


def render(digest: Digest) -> str:
    """Render a digest as the user turn. Keep this stable — it is the whole input."""
    age_days = (time.time() - digest.mtime) / 86400
    lines = [
        f"project: {digest.project}",
        f"working directory: {digest.cwd or 'unknown'}",
        f"git branch: {digest.git_branch or 'unknown'}",
        f"last touched: {age_days:.0f} days ago",
        f"size: {digest.size_bytes / 1024:.0f} KB "
        f"({digest.user_turns} user turns, {digest.assistant_turns} assistant turns)",
        f"tools used: {', '.join(digest.tools) or 'none'}",
        f"errors recorded: {'yes' if digest.had_errors else 'no'}",
        f"title: {digest.title or 'untitled'}",
        "",
        f"first prompt:\n{digest.first_prompt or '(none)'}",
        "",
        f"last prompt:\n{digest.last_prompt or '(none)'}",
    ]
    return "\n".join(lines)


def _params(digest: Digest) -> dict:
    return {
        "model": MODEL,
        "max_tokens": MAX_TOKENS,
        "system": SYSTEM,
        "messages": [{"role": "user", "content": render(digest)}],
        "output_config": {"format": {"type": "json_schema", "schema": SCHEMA}},
    }


def _parse(text: str) -> Decision:
    data = json.loads(text)
    return Decision(data["decision"], data["reason"], data.get("confidence", "medium"))


def classify_sync(client, digests: Iterable[Digest]) -> dict[str, Decision]:
    """One request per session. Use for small runs and for testing."""
    out: dict[str, Decision] = {}
    for digest in digests:
        response = client.messages.create(**_params(digest))
        text = next(b.text for b in response.content if b.type == "text")
        out[digest.path] = _parse(text)
    return out


def classify_batch(client, digests: Iterable[Digest], poll_seconds: int = 30, log=print):
    """Half-price bulk path. Blocks until the batch ends, then keys results by path."""
    digests = list(digests)
    if not digests:
        return {}

    by_id = {f"s{i}": d for i, d in enumerate(digests)}
    batch = client.messages.batches.create(
        requests=[
            {"custom_id": cid, "params": _params(d)} for cid, d in by_id.items()
        ]
    )
    log(f"batch {batch.id} submitted with {len(by_id)} requests")

    while True:
        batch = client.messages.batches.retrieve(batch.id)
        if batch.processing_status == "ended":
            break
        counts = batch.request_counts
        log(f"  {batch.processing_status}: {counts.succeeded} done, {counts.processing} running")
        time.sleep(poll_seconds)

    out: dict[str, Decision] = {}
    for result in client.messages.batches.results(batch.id):
        digest = by_id[result.custom_id]
        if result.result.type != "succeeded":
            # Never invent a decision from a failed request — fall back to keeping.
            out[digest.path] = Decision(
                "keep", f"classification {result.result.type}; kept by default", "low"
            )
            continue
        text = next(b.text for b in result.result.message.content if b.type == "text")
        out[digest.path] = _parse(text)
    return out


def estimate_tokens(client, digests: list[Digest], sample: int = 10) -> dict:
    """Extrapolate batch cost from a token count of a real sample."""
    if not digests:
        return {"sessions": 0, "input_tokens": 0, "usd_batch": 0.0}
    probe = digests[: min(sample, len(digests))]
    counted = sum(
        client.messages.count_tokens(
            model=MODEL,
            system=SYSTEM,
            messages=[{"role": "user", "content": render(d)}],
        ).input_tokens
        for d in probe
    )
    per_session = counted / len(probe)
    total_in = per_session * len(digests)
    total_out = 60 * len(digests)  # the schema caps output at a couple of sentences
    usd = (total_in / 1e6 * 1.00 + total_out / 1e6 * 5.00) * 0.5  # batch is half price
    return {
        "sessions": len(digests),
        "input_tokens": int(total_in),
        "output_tokens": int(total_out),
        "usd_batch": round(usd, 4),
    }
