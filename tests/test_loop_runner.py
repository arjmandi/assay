"""The player loop as the batch runner's player.command, end to end: the
counter example through the real launcher, CLI and daemon, with no Stop hook
configured (the 1.5.1 runner installs none), the loop (scripted backend, so
no model) driving the world with Bash calls to `$ASSAY` until WIN; the
transcript and the request log in the state directory, the report read for
tokens and dollars. Also the `{state_dir}` and `{session}` fills, and the
l151 job file (the basis job of varh0a and varh0b with only its name,
description and player.command changed, dry-run clean)."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

from conftest import stop_run

from assay_loop import cli as loop_cli

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
jobs = importlib.import_module("tools.eval.jobs")
COUNTER_WORLD = REPO / "examples" / "counter_world.py"
COUNTER_REGISTRY = REPO / "examples" / "example_registry.json"
JOBS = REPO / "bench" / "arcagi" / "jobs"


def _relative(target: Path, start: Path) -> str:
    return os.path.relpath(target, start)


def _bash(ident: str, command: str) -> dict:
    return {"type": "tool_use", "id": ident, "name": "Bash", "input": {"command": command}}


def test_the_loop_as_the_runners_player_reaches_win(tmp_path):
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / "prompt.md").write_text("Play {{WORLD}} in {{RUN_DIR}} with the assay command, budget {{BUDGET}}.\n")
    usage = {"input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    script = jobs_dir / "replies.json"
    script.write_text(json.dumps([
        {"content": [{"type": "text", "text": "Look first."}, _bash("t1", '"$ASSAY" status')], "usage": usage},
        {"content": [_bash("t2", '"$ASSAY" act INC amount=2 --predict "change"')], "usage": usage},
        {"content": [_bash("t3", '"$ASSAY" act INC amount=1 --predict "change"')], "usage": usage},
        {"content": [{"type": "text", "text": "The counter is at 3: WIN."}], "usage": usage},
    ]))
    design = {
        "name": "lp",
        "adapter": _relative(COUNTER_WORLD, jobs_dir) + ":factory",
        "concurrency": 1,
        "max_sessions": 2,
        "max_hours": 0.5,
        "player": {"model": "claude-haiku-5-5", "command": [
            "{repo}/bin/assay-loop", "--backend", "scripted", "--script", str(script), "--model", "{model}",
            "-p", "{prompt}", "--output-format", "json", "--max-budget-usd", "1",
            "--transcript", "{state_dir}/transcripts/{job}.s{session}.jsonl",
            "--request-log", "{state_dir}/requests/{job}.s{session}.jsonl",
        ]},
        "worlds": [{"id": "counterdemo", "levels": 1, "budget": 40, "registry": _relative(COUNTER_REGISTRY, jobs_dir)}],
        "arms": [{"name": "a", "prompt": "prompt.md"}],
        "seeds": [1],
    }
    path = jobs_dir / "d.json"
    path.write_text(json.dumps(design, indent=2))
    state = tmp_path / "state"
    job = "lp-counterdemo-a-s1"
    run = state / "runs" / job
    env = {**os.environ, "ASSAY_PYTHON": sys.executable}
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "tools.eval", "--jobs", str(path), "--state-dir", str(state), "--poll-seconds", "0.2"],
            cwd=REPO, env=env, capture_output=True, text=True, timeout=240,
        )
        out = completed.stdout
        assert completed.returncode == 0, out + completed.stderr
        assert f"DONE | {job} | WIN | 1 session(s) | paid actions 2" in out
        report = json.loads((state / "sessions" / f"{job}.s1.player.out").read_text())
        assert report["subtype"] == "success" and report["num_turns"] == 4
        assert report["result"] == "The counter is at 3: WIN."
        # Four turns at (1000 * 0.10 + 100 * 0.50) / 1e6 each.
        rows = [json.loads(line) for line in (state / "results.jsonl").read_text().splitlines()]
        assert [(row["outcome"], row["paid_actions"], row["dollars"], row["tokens"]["total"]) for row in rows] == [
            ("WIN", 2, 0.0006, 4400)]
        # No Stop hook anywhere: the runner wrote no settings into the run
        # directory, the ledger has no gate decisions, and the loop ended on
        # its own when a reply held no tool call.
        ledger = json.loads((state / "sessions" / f"{job}.json").read_text())
        assert len(ledger) == 1 and "gate" not in ledger[0] and ledger[0]["exit_code"] == 0
        assert not (run / ".claude").exists()
        assert report["stop_reason"] == "end_turn"
        # The transcript and the request log, in the state directory, not the run's.
        transcript = state / "transcripts" / f"{job}.s1.jsonl"
        lines = [json.loads(line) for line in transcript.read_text().splitlines()]
        assert [line["type"] for line in lines] == ["user", "assistant"] * 4
        assert "RESULT | GAME_COMPLETE" in json.dumps(lines[6]["message"]["content"])
        header, *requests = [json.loads(line) for line in (state / "requests" / f"{job}.s1.jsonl").read_text().splitlines()]
        assert header["purpose"] == "session" and header["model"] == "claude-haiku-5-5"
        assert [entry["tool_calls"] for entry in requests] == [1, 1, 1, 0]
        assert not list(run.rglob("*.jsonl.tmp")) and not (run / "transcripts").exists()
        events = [json.loads(line) for line in (run / ".assay" / "events.jsonl").read_text().splitlines()]
        assert events[-1]["state"] == "WIN"
    finally:
        stop_run(run)


def test_the_state_dir_and_session_fills(tmp_path):
    runner = importlib.import_module("tools.eval.runner")
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / "p.md").write_text("x\n")
    path = jobs_dir / "d.json"
    path.write_text(json.dumps({
        "name": "f", "adapter": _relative(COUNTER_WORLD, jobs_dir) + ":factory", "concurrency": 1, "max_sessions": 1,
        "max_hours": 0.1, "player": {"model": "m", "command": ["p", "{state_dir}/{job}.s{session}.jsonl", "{session}"]},
        "worlds": [{"id": "counterdemo", "budget": 40, "registry": _relative(COUNTER_REGISTRY, jobs_dir)}],
        "arms": [{"name": "a", "prompt": "p.md"}], "seeds": [1],
    }))
    design = jobs.load_design(path)
    queue = runner.Runner(design, state_dir=tmp_path / "state", launcher=["assay"])
    argv = queue.player_command(design.jobs[0], 3, "PROMPT")
    assert argv == ["p", f"{(tmp_path / 'state').resolve()}/f-counterdemo-a-s1.s3.jsonl", "3"]


# The basis job as varh0a and varh0b ran it (ASSAY 1.5.1 plus the GAME_OVER
# guard, Claude Code as the player), every key but name, description and
# player.command, its paths relative to bench/arcagi/jobs.
BASIS_LEVELS = {
    "ar25": 8, "bp35": 9, "cd82": 6, "cn04": 6, "dc22": 6, "ft09": 6, "g50t": 7, "ka59": 7, "lf52": 10,
    "lp85": 8, "ls20": 7, "m0r0": 6, "r11l": 6, "re86": 8, "s5i5": 8, "sb26": 8, "sc25": 6, "sk48": 8,
    "sp80": 6, "su15": 9, "tn36": 7, "tr87": 6, "tu93": 9, "vc33": 7, "wa30": 9,
}
BASIS = {
    "adapter": "../adapter.py:factory",
    "concurrency": 4,
    "max_sessions": 3,
    "max_hours": 4,
    "player": {"model": "claude-haiku-5-5"},
    "worlds": [{"id": world, "levels": levels, "budget": 1500, "registry": "../registry_1500.json"}
               for world, levels in BASIS_LEVELS.items()],
    "arms": [{
        "name": "haiku55", "model": "claude-haiku-5-5", "description": "gated, Haiku 5.5, ASSAY 1.5.1 + guard, medium",
        "prompt": "../../../tools/eval/prompts/e1_player.md", "constitution": "../../../CONSTITUTION.md",
    }],
    "seeds": [1],
}


def test_the_l151_job_file_is_the_basis_job_with_only_the_player_changed(tmp_path):
    design = json.loads((JOBS / "loop-haiku-5-5-l151.json").read_text())
    assert design["name"] == "l151h55"
    command = design["player"]["command"]
    assert command == [
        "{repo}/bin/assay-loop", "--model", "{model}", "-p", "{prompt}", "--output-format", "json",
        "--effort", "medium", "--thinking-display", "summarized", "--max-budget-usd", "15",
        "--budget-notice", "--persistence-note",
        "--transcript", "{state_dir}/transcripts/{job}.s{session}.jsonl",
        "--request-log", "{state_dir}/requests/{job}.s{session}.jsonl",
    ]
    del design["name"], design["description"], design["player"]["command"]
    # No stop_gate key and no registry overlay: the basis had neither.
    assert design == BASIS
    done = subprocess.run(
        [sys.executable, "-m", "tools.eval", "--jobs", str(JOBS / "loop-haiku-5-5-l151.json"), "--dry-run",
         "--state-dir", str(tmp_path / "state")],
        cwd=REPO, capture_output=True, text=True, timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "DRY RUN | l151h55 | 25 job(s) | concurrency 4 | max sessions 3 | 4h per session" in done.stdout
    assert f"{REPO}/bin/assay-loop --model claude-haiku-5-5 -p " in done.stdout
    # No --context-limit: the model's own window, as the basis Claude Code sessions had.
    assert "--max-budget-usd 15 --budget-notice --persistence-note --transcript" in done.stdout
    assert "--context-limit" not in done.stdout
    assert f"--transcript {tmp_path / 'state'}/transcripts/l151h55-ar25-haiku55-s1.s1.jsonl" in done.stdout
    assert f"--registry {REPO}/bench/arcagi/registry_1500.json" in done.stdout
    assert "Stop gate" not in done.stdout and ".claude" not in done.stdout
    assert not (tmp_path / "state").exists()


def test_every_loop_command_in_a_job_file_parses_with_the_loops_own_parser(tmp_path):
    """A flag the loop does not know fails here, not at launch: every job file
    whose player is bin/assay-loop, its command filled with stand-in values,
    through the loop's argument parser."""
    fills = {"model": "claude-haiku-5-5", "prompt": "PROMPT", "prompt_file": "p.md", "run_dir": "run", "world": "w",
             "job": "j", "seed": "1", "assay": "assay", "repo": str(REPO), "python": sys.executable,
             "state_dir": str(tmp_path), "session": "1"}
    found = []
    for path in sorted(REPO.glob("bench/*/jobs/*.json")) + sorted(REPO.glob("worlds/**/jobs/*.json")):
        command = json.loads(path.read_text()).get("player", {}).get("command") or []
        if not command or not command[0].endswith("bin/assay-loop"):
            continue
        argv = [jobs.COMMAND_PLACEHOLDER.sub(lambda match: fills[match.group(1)], argument) for argument in command[1:]]
        args = loop_cli.parser().parse_args(argv)
        found.append((path.name, args.context_limit, args.effort, args.budget_notice, args.persistence_note))
    assert found == [("loop-haiku-5-5-l151.json", None, "medium", True, True)]
    try:
        loop_cli.parser().parse_args(["--model", "m", "--context-limt", "240000"])
    except SystemExit as stop:
        assert stop.code == 2
    else:
        raise AssertionError("a misspelled flag parsed")
