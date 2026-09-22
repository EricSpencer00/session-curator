import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from session_curator import archive as archive_mod
from session_curator import desktop
from session_curator import rules
from session_curator.cli import main
from session_curator.digest import build_digest


def write_session(root: Path, project: str, session_id: str, records, age_days=0.0):
    d = root / project
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{session_id}.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n")
    if age_days:
        old = time.time() - age_days * 86400
        os.utime(path, (old, old))
    return path


def turn(role, text, **extra):
    rec = {"type": role, "message": {"content": [{"type": "text", "text": text}]}}
    rec.update(extra)
    return rec


def write_desktop_entry(
    root: Path,
    session_id: str,
    *,
    now: float,
    age_days: float | None,
    cwd: str = "",
    title: str = "",
    cli_session_id: str | None = None,
    turns: int = 1,
    is_running: bool = False,
):
    path = root / "workspace" / "profile" / f"local_{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = {
        "sessionId": session_id,
        "cwd": cwd,
        "title": title,
        "completedTurns": turns,
        "isRunning": is_running,
    }
    if cli_session_id is not None:
        raw["cliSessionId"] = cli_session_id
    if age_days is not None:
        raw["lastActivityAt"] = (now - age_days * 86400) * 1000
    path.write_text(json.dumps(raw) + "\n")
    return path


def desktop_tool_turn(name: str, file_path: str):
    return {
        "type": "assistant",
        "message": {
            "content": [
                {
                    "type": "tool_use",
                    "name": name,
                    "input": {"file_path": file_path},
                }
            ]
        },
    }


# --- digest ---------------------------------------------------------------


def test_digest_extracts_identifying_fields(tmp_path):
    path = write_session(
        tmp_path, "-Users-eric-GitHub-thing", "abc",
        [
            turn("user", "start the fine tune", cwd="/Users/eric/GitHub/thing", gitBranch="main"),
            {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {}}]}},
            {"type": "custom-title", "customTitle": "Fine tune run"},
            {"type": "last-prompt", "lastPrompt": "now evaluate the checkpoint"},
            {"type": "queue-operation", "operation": "enqueue"},
        ],
    )
    d = build_digest(path)
    assert d.pending_prompts == 1
    assert d.title == "Fine tune run"
    assert d.first_prompt == "start the fine tune"
    assert d.last_prompt == "now evaluate the checkpoint"
    assert d.cwd == "/Users/eric/GitHub/thing"
    assert d.git_branch == "main"
    assert d.tools == ["Bash"]
    assert d.user_turns == 1 and d.assistant_turns == 1


def test_pending_prompts_is_a_ledger_balance_not_a_count(tmp_path):
    """enqueue/dequeue/remove net out; a busy finished session has zero pending."""
    records = [
        {"type": "queue-operation", "operation": "enqueue"},
        {"type": "queue-operation", "operation": "enqueue"},
        {"type": "queue-operation", "operation": "dequeue"},
        {"type": "queue-operation", "operation": "remove"},
    ]
    assert build_digest(write_session(tmp_path, "p", "settled", records)).pending_prompts == 0

    records.append({"type": "queue-operation", "operation": "enqueue"})
    assert build_digest(write_session(tmp_path, "p", "pending", records)).pending_prompts == 1


def test_pending_prompts_counts_records_beyond_the_sampled_window(tmp_path):
    """The balance needs a full scan — head/tail sampling would miss the middle."""
    filler = [turn("user", f"turn {i}") for i in range(1200)]
    records = (
        [{"type": "queue-operation", "operation": "enqueue"}]
        + filler
        + [{"type": "queue-operation", "operation": "dequeue"}]
    )
    path = write_session(tmp_path, "p", "big", records)
    assert build_digest(path).pending_prompts == 0


def test_digest_counts_subagents_and_their_bytes(tmp_path):
    path = write_session(tmp_path, "p", "parent", [turn("user", "go")])
    sidecar = path.with_suffix("") / "subagents"
    sidecar.mkdir(parents=True)
    (sidecar / "agent-1.jsonl").write_text('{"type":"user"}\n')
    (sidecar / "agent-2.jsonl").write_text('{"type":"user"}\n')
    d = build_digest(path)
    assert d.subagents == 2
    assert d.size_bytes > path.stat().st_size


def test_digest_survives_corrupt_lines(tmp_path):
    path = tmp_path / "p" / "x.jsonl"
    path.parent.mkdir()
    path.write_text('{"type":"user","message":{"content":"hi"}}\nnot json at all\n{"bad\n')
    d = build_digest(path)
    assert d.user_turns == 1


# --- rails ----------------------------------------------------------------


def digest_for(tmp_path, **kw):
    records = kw.pop("records", [turn("user", "a"), turn("user", "b"), turn("user", "c")])
    age = kw.pop("age_days", 30)
    path = write_session(tmp_path, kw.pop("project", "proj"), "sess", records, age_days=age)
    d = build_digest(path)
    for key, value in kw.items():
        setattr(d, key, value)
    return d


def test_recent_sessions_are_always_kept(tmp_path):
    d = digest_for(tmp_path, age_days=1)
    assert rules.triage(d, days=3).decision == rules.KEEP


def test_protected_path_beats_age(tmp_path):
    d = digest_for(tmp_path, age_days=400, cwd="/Users/eric/GitHub/prove-TLA")
    v = rules.triage(d, days=3)
    assert v.decision == rules.KEEP and v.rule == "protected"


def test_queued_work_is_kept(tmp_path):
    d = digest_for(tmp_path, age_days=90, pending_prompts=12)
    v = rules.triage(d, days=3)
    assert v.decision == rules.KEEP and v.rule == "queued"


def test_live_worktree_is_kept(tmp_path):
    live = tmp_path / "wt"
    live.mkdir()
    d = digest_for(tmp_path, age_days=90, project="repo--claude-worktrees-abc", cwd=str(live))
    assert rules.triage(d, days=3).rule == "live-worktree"


def test_deleted_worktree_is_not_kept_by_that_rule(tmp_path):
    d = digest_for(tmp_path, age_days=90, project="repo--claude-worktrees-abc",
                   cwd=str(tmp_path / "gone"))
    assert rules.triage(d, days=3).rule != "live-worktree"


def test_trivial_session_archives_without_asking(tmp_path):
    d = digest_for(tmp_path, age_days=90, records=[turn("user", "hi")])
    v = rules.triage(d, days=3)
    assert v.decision == rules.ARCHIVE and v.rule == "trivial"


def test_substantial_old_session_defers_to_classifier(tmp_path):
    d = digest_for(tmp_path, age_days=90, tools=["Bash", "Edit"])
    assert rules.triage(d, days=3).decision == rules.ASK


# --- plan -> apply -> restore round trip ----------------------------------


def test_round_trip_archives_then_restores(tmp_path, capsys):
    projects = tmp_path / "projects"
    archive = tmp_path / "archive"
    plan_file = tmp_path / "plan.json"

    keep = write_session(projects, "live", "keepme", [turn("user", "recent")], age_days=0)
    drop = write_session(projects, "old", "dropme", [turn("user", "hi")], age_days=90)

    argv = ["--projects", str(projects), "--archive", str(archive)]
    assert main(argv + ["plan", "--days", "3", "--no-classify", "--out", str(plan_file)]) == 0

    plan = json.loads(plan_file.read_text())
    assert plan["to_archive"] == 1
    assert plan["moves"][0]["session_id"] == "dropme"

    assert main(argv + ["apply", str(plan_file)]) == 0
    assert not drop.exists(), "archived session should have left the live tree"
    assert keep.exists(), "recent session must not be touched"
    assert (archive / "old" / "dropme.jsonl").exists()

    assert main(argv + ["restore"]) == 0
    assert drop.exists(), "restore must put the transcript back where it came from"
    assert archive_mod.read_manifest(archive) == []


def test_subagents_travel_with_their_session(tmp_path):
    """A session's subagent transcripts must never be split from their parent."""
    projects, archive = tmp_path / "projects", tmp_path / "archive"
    plan_file = tmp_path / "plan.json"
    parent = write_session(projects, "old", "dropme", [turn("user", "hi")], age_days=90)
    sidecar = parent.with_suffix("") / "subagents"
    sidecar.mkdir(parents=True)
    (sidecar / "agent-1.jsonl").write_text('{"type":"user"}\n')

    argv = ["--projects", str(projects), "--archive", str(archive)]
    main(argv + ["plan", "--days", "3", "--no-classify", "--out", str(plan_file)])
    main(argv + ["apply", str(plan_file)])

    assert not parent.with_suffix("").exists(), "sidecar left behind in the live tree"
    assert (archive / "old" / "dropme" / "subagents" / "agent-1.jsonl").exists()

    main(argv + ["restore"])
    assert (sidecar / "agent-1.jsonl").exists(), "sidecar not restored with its session"


def test_memory_directory_is_never_treated_as_a_session(tmp_path):
    """<project>/memory/ holds persistent memory, not transcripts. Never touch it."""
    projects = tmp_path / "projects"
    mem = projects / "proj" / "memory"
    mem.mkdir(parents=True)
    (mem / "note.jsonl").write_text('{"type":"user"}\n')
    write_session(projects, "proj", "real", [turn("user", "hi")], age_days=90)

    from session_curator.digest import iter_digests
    ids = [d.session_id for d in iter_digests(projects)]
    assert ids == ["real"]


def test_apply_dry_run_moves_nothing(tmp_path):
    projects = tmp_path / "projects"
    archive = tmp_path / "archive"
    plan_file = tmp_path / "plan.json"
    drop = write_session(projects, "old", "dropme", [turn("user", "hi")], age_days=90)

    argv = ["--projects", str(projects), "--archive", str(archive)]
    main(argv + ["plan", "--days", "3", "--no-classify", "--out", str(plan_file)])
    main(argv + ["apply", str(plan_file), "--dry-run"])
    assert drop.exists()


def test_unclassified_ambiguous_sessions_are_kept_not_archived(tmp_path):
    """--no-classify must never archive something the rails could not decide."""
    projects = tmp_path / "projects"
    plan_file = tmp_path / "plan.json"
    write_session(
        projects, "old", "ambiguous",
        [turn("user", "a"), turn("user", "b"), turn("user", "c"),
         {"type": "assistant", "message": {"content": [
             {"type": "tool_use", "name": "Bash", "input": {}}]}}],
        age_days=90,
    )
    main(["--projects", str(projects), "--archive", str(tmp_path / "a"),
          "plan", "--days", "3", "--no-classify", "--out", str(plan_file)])
    plan = json.loads(plan_file.read_text())
    assert plan["to_archive"] == 0
    assert plan["kept"][0]["rule"] == "skipped"


def test_restore_targets_a_single_session(tmp_path):
    projects, archive = tmp_path / "projects", tmp_path / "archive"
    plan_file = tmp_path / "plan.json"
    a = write_session(projects, "old", "aaaa1111", [turn("user", "hi")], age_days=90)
    b = write_session(projects, "old", "bbbb2222", [turn("user", "hi")], age_days=90)

    argv = ["--projects", str(projects), "--archive", str(archive)]
    main(argv + ["plan", "--days", "3", "--no-classify", "--out", str(plan_file)])
    main(argv + ["apply", str(plan_file)])
    assert not a.exists() and not b.exists()

    main(argv + ["restore", "--session", "aaaa"])
    assert a.exists() and not b.exists()

    left = archive_mod.read_manifest(archive)
    assert [m.session_id for m in left] == ["bbbb2222"], "restoring one session dropped the other's ledger entry"
    main(argv + ["restore", "--session", "bbbb"])
    assert b.exists()


def test_manifest_survives_a_crash_during_restore(tmp_path, monkeypatch):
    """A kill while rewriting the ledger must not lose the other entries."""
    projects, archive = tmp_path / "projects", tmp_path / "archive"
    plan_file = tmp_path / "plan.json"
    write_session(projects, "old", "aaaa1111", [turn("user", "hi")], age_days=90)
    write_session(projects, "old", "bbbb2222", [turn("user", "hi")], age_days=90)

    argv = ["--projects", str(projects), "--archive", str(archive)]
    main(argv + ["plan", "--days", "3", "--no-classify", "--out", str(plan_file)])
    main(argv + ["apply", str(plan_file)])

    def die(src, dst):
        raise KeyboardInterrupt

    monkeypatch.setattr(archive_mod.os, "replace", die)
    with pytest.raises(KeyboardInterrupt):
        archive_mod.restore(archive, session_id="aaaa")

    assert sorted(m.session_id for m in archive_mod.read_manifest(archive)) == [
        "aaaa1111", "bbbb2222"]


def test_manifest_records_each_move_as_it_happens(tmp_path, monkeypatch):
    """A crash mid-loop must not leave archived files without a ledger entry."""
    projects, archive = tmp_path / "projects", tmp_path / "archive"
    a = write_session(projects, "old", "aaaa1111", [turn("user", "hi")], age_days=90)
    b = write_session(projects, "old", "bbbb2222", [turn("user", "hi")], age_days=90)

    moves = [
        archive_mod.Move(
            session_id=path.stem, project="old", source=str(path),
            destination=str(archive / "old" / path.name),
            reason="old", rule="age", confidence="high", archived_at="now",
        )
        for path in (a, b)
    ]

    real_move = archive_mod.shutil.move

    def move_then_die(src, dst):
        if "bbbb2222" in str(src):
            raise KeyboardInterrupt
        return real_move(src, dst)

    monkeypatch.setattr(archive_mod.shutil, "move", move_then_die)
    with pytest.raises(KeyboardInterrupt):
        archive_mod.apply_moves(moves, archive)

    assert not a.exists() and b.exists()
    assert [m.session_id for m in archive_mod.read_manifest(archive)] == ["aaaa1111"]


# --- doctor ---------------------------------------------------------------


def test_doctor_flags_a_low_cleanup_period(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 3}))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert main(["doctor"]) == 1
    assert "3650" in capsys.readouterr().out


def test_doctor_passes_when_cleanup_is_disabled(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 3650}))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert main(["doctor"]) == 0


def test_plan_and_apply_warn_about_a_low_cleanup_period(tmp_path, monkeypatch, capsys):
    """A user who never runs doctor still gets the warning before the cleanup races us."""
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 30}))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    projects = tmp_path / "projects"
    plan_file = tmp_path / "plan.json"
    write_session(projects, "old", "dropme", [turn("user", "hi")], age_days=90)

    argv = ["--projects", str(projects), "--archive", str(tmp_path / "archive")]
    main(argv + ["plan", "--days", "3", "--no-classify", "--out", str(plan_file)])
    assert "cleanupPeriodDays is 30" in capsys.readouterr().out

    main(argv + ["apply", str(plan_file), "--dry-run"])
    assert "cleanupPeriodDays is 30" in capsys.readouterr().out


def test_plan_is_quiet_when_the_cleanup_period_is_safe(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".claude" / "settings.json").write_text(json.dumps({"cleanupPeriodDays": 3650}))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))

    projects = tmp_path / "projects"
    write_session(projects, "old", "dropme", [turn("user", "hi")], age_days=90)
    main(["--projects", str(projects), "--archive", str(tmp_path / "archive"),
          "plan", "--days", "3", "--no-classify", "--out", str(tmp_path / "plan.json")])
    assert "cleanupPeriodDays" not in capsys.readouterr().out


# --- desktop plan ---------------------------------------------------------


def test_desktop_plan_writes_targets_and_keep_reasons(tmp_path, monkeypatch, capsys):
    now = 1_800_000_000.0
    store = tmp_path / "desktop-store"
    projects = tmp_path / "projects"
    out = tmp_path / "nested" / "desktop-plan.json"
    dirty_cwd = str(tmp_path / "repo")
    worktree_cwd = tmp_path / "repo" / ".claude" / "worktrees" / "branch"
    worktree_cwd.mkdir(parents=True)
    dirty_file = Path(dirty_cwd) / "draft.py"

    write_desktop_entry(store, "target", now=now, age_days=10, title="Archive me")
    write_desktop_entry(
        store, "recent", now=now, age_days=1, cli_session_id="recent-cli"
    )
    write_session(projects, "encoded", "recent-cli", [turn("user", "hello")])
    write_desktop_entry(
        store, "unanswered", now=now, age_days=10, cli_session_id="unanswered-cli"
    )
    write_session(projects, "encoded", "unanswered-cli", [turn("user", "continue")])
    write_desktop_entry(
        store,
        "dirty",
        now=now,
        age_days=10,
        cwd=dirty_cwd,
        cli_session_id="dirty-cli",
    )
    write_session(
        projects,
        "encoded",
        "dirty-cli",
        [desktop_tool_turn("Edit", str(dirty_file))],
    )
    write_desktop_entry(
        store,
        "worktree",
        now=now,
        age_days=10,
        cwd=str(worktree_cwd),
        cli_session_id="worktree-cli",
    )
    write_session(projects, "encoded", "worktree-cli", [turn("user", "work")])
    write_desktop_entry(
        store,
        "running",
        now=now,
        age_days=10,
        cli_session_id="running-cli",
        is_running=True,
    )
    write_session(projects, "encoded", "running-cli", [turn("user", "work")])
    snapshot = {
        path: path.read_bytes()
        for path in store.rglob("*.json")
    }

    monkeypatch.setattr(
        desktop,
        "_dirty_paths",
        lambda cwd: {str(dirty_file)} if cwd == dirty_cwd else set(),
    )
    monkeypatch.setattr(
        desktop,
        "_worktree_holds_work",
        lambda cwd: cwd == str(worktree_cwd),
    )
    monkeypatch.setattr(desktop.time, "time", lambda: now)

    assert main([
        "desktop-plan",
        "--store", str(store),
        "--transcripts", str(projects),
        "--days", "3",
        "--out", str(out),
    ]) == 0

    plan = json.loads(out.read_text())
    assert plan["total_scanned"] == 6
    assert plan["to_archive"] == 1
    assert [item["session_id"] for item in plan["targets"]] == ["target"]
    kept = {item["session_id"]: item["reasons"] for item in plan["kept"]}
    assert "recently active" in kept["recent"]
    assert "ends on an unanswered message" in kept["unanswered"]
    assert "edited files are still uncommitted" in kept["dirty"]
    assert "worktree holds uncommitted or unpushed work" in kept["worktree"]
    assert "currently running" in kept["running"]
    assert all(path.read_bytes() == contents for path, contents in snapshot.items())
    assert "1 archive targets" in capsys.readouterr().out


def test_desktop_plan_keeps_missing_activity_timestamp(tmp_path):
    now = 1_800_000_000.0
    store = tmp_path / "desktop-store"
    entry = write_desktop_entry(store, "unknown", now=now, age_days=None)

    sessions = desktop.load_store(store, tmp_path / "projects", now=now)
    plan = desktop.build_plan(sessions, min_idle_days=3, created_at="fixed")

    assert entry.exists()
    assert plan["to_archive"] == 0
    assert plan["kept"][0]["reasons"] == ["last activity is unavailable"]
    assert plan["created_at"] == "fixed"


def test_desktop_store_accepts_iso_activity_timestamps(tmp_path):
    now = 1_800_000_000.0
    store = tmp_path / "desktop-store"
    entry = write_desktop_entry(store, "iso", now=now, age_days=None)
    raw = json.loads(entry.read_text())
    raw["lastActivityAt"] = datetime.fromtimestamp(
        now - 4 * 86400, tz=timezone.utc
    ).isoformat()
    entry.write_text(json.dumps(raw))

    sessions = desktop.load_store(store, tmp_path / "projects", now=now)

    assert sessions[0].idle_days == pytest.approx(4.0)


# --- a plan goes stale ----------------------------------------------------


def test_apply_skips_a_session_resumed_since_the_plan(tmp_path, capsys):
    """The plan is a snapshot. A session that came back to life keeps its transcript."""
    projects, archive = tmp_path / "projects", tmp_path / "archive"
    plan_file = tmp_path / "plan.json"
    drop = write_session(projects, "old", "dropme", [turn("user", "hi")], age_days=90)
    other = write_session(projects, "old", "alsodrop", [turn("user", "hi")], age_days=90)

    argv = ["--projects", str(projects), "--archive", str(archive)]
    main(argv + ["plan", "--days", "3", "--no-classify", "--out", str(plan_file)])

    drop.write_text(drop.read_text() + json.dumps(turn("user", "back to work")) + "\n")

    assert main(argv + ["apply", str(plan_file)]) == 0
    assert drop.exists(), "a resumed session must not be archived out from under the work"
    assert not other.exists(), "the still-idle session should still be archived"
    assert "touched since the plan" in capsys.readouterr().out


def test_apply_falls_back_to_the_plan_timestamp_when_the_mtime_is_missing(tmp_path):
    """Plans written before source_mtime existed still get the re-check."""
    projects, archive = tmp_path / "projects", tmp_path / "archive"
    plan_file = tmp_path / "plan.json"
    drop = write_session(projects, "old", "dropme", [turn("user", "hi")], age_days=90)

    argv = ["--projects", str(projects), "--archive", str(archive)]
    main(argv + ["plan", "--days", "3", "--no-classify", "--out", str(plan_file)])
    plan = json.loads(plan_file.read_text())
    for move in plan["moves"]:
        del move["source_mtime"]
    plan_file.write_text(json.dumps(plan))

    drop.write_text(drop.read_text() + json.dumps(turn("user", "back to work")) + "\n")

    assert main(argv + ["apply", str(plan_file)]) == 0
    assert drop.exists()
