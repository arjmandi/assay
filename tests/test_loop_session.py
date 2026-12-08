"""The player loop's session (src/assay_loop/loop.py) with the scripted
backend: several tool calls in one reply run in order and come back in one
user message, the stop reasons (a cut reply, a refusal, the end), the turn
cap, compaction at a small context limit (the handoff record checked, a
refused record asked for once more, two refusals ending in the fallback
note, the counts), the budget notice (placement, text, the same bytes in
every later request), the persistence note, the budget stop, the report in
the shape the batch runner reads, the transcript as Claude Code lines, and
the Stop and PreToolUse hooks by Claude Code's protocol: a hook that blocks
once, one that blocks by exit status 2, the cap of eight consecutive
continuations, the real hooks/stop_gate.py on a run directory, and no hook
at all when the run directory has no settings file. No model, no network."""

from __future__ import annotations

import importlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from assay_loop.backends import ScriptedBackend
from assay_loop import backends, loop
from assay_loop.loop import (
    COMPACT_FALLBACK,
    COMPACT_HEADINGS,
    COMPACT_MIN_CHARS,
    COMPACT_PREAMBLE,
    COMPACT_REQUEST,
    COMPACT_RESUME,
    COMPACT_RETRY,
    CUT_NOTE,
    CUT_TOOL_NOTE,
    NOTICE_LABEL,
    PERSISTENCE_NOTE,
    Options,
    Session,
    summary_problem,
)

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
results = importlib.import_module("tools.eval.results")
compare = importlib.import_module("tools.eval.compare")
eval_session = importlib.import_module("tools.eval.session")
LOOP = REPO / "bin" / "assay-loop"


def bash(ident: str, command: str) -> dict[str, Any]:
    return {"type": "tool_use", "id": ident, "name": "Bash", "input": {"command": command}}


def text(value: str) -> dict[str, Any]:
    return {"type": "text", "text": value}


def usage(prompt: int = 100, output: int = 10) -> dict[str, int]:
    return {"input_tokens": prompt, "output_tokens": output, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}


def _session(tmp_path: Path, replies: list[dict[str, Any]], *, stop: list[str] | None = None,
             pre: list[tuple[str, str]] | None = None, **options: Any) -> tuple[Session, ScriptedBackend, Path]:
    """A session on a fresh run directory; its hooks, like Claude Code's, are
    read from the settings when the session starts."""
    run = tmp_path / "run"
    run.mkdir(parents=True, exist_ok=True)
    if stop is not None or pre is not None:
        _settings(run, stop or [], pre)
    script = tmp_path / "script.json"
    script.write_text(json.dumps(replies))
    backend = ScriptedBackend(script)
    options.setdefault("transcript", tmp_path / "logs" / "t.jsonl")
    options.setdefault("request_log", tmp_path / "logs" / "r.jsonl")
    session = Session(Options(model=options.pop("model", "claude-haiku-5-5"), prompt="Do the task.", cwd=run, **options), backend)
    return session, backend, run


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def _settings(run: Path, stop_commands: list[str], pre: list[tuple[str, str]] | None = None) -> None:
    hooks: dict[str, Any] = {"Stop": [{"hooks": [{"type": "command", "command": command, "timeout": 30}]} for command in stop_commands]}
    if pre:
        hooks["PreToolUse"] = [{"matcher": matcher, "hooks": [{"type": "command", "command": command}]} for matcher, command in pre]
    (run / ".claude").mkdir(exist_ok=True)
    (run / ".claude" / "settings.json").write_text(json.dumps({"hooks": hooks}))


def test_several_tool_calls_run_in_order_and_return_in_one_message(tmp_path):
    session, backend, run = _session(tmp_path, [
        {"content": [text("Two steps."), bash("t1", "echo one > f.txt"), bash("t2", "cat f.txt"),
                     {"type": "tool_use", "id": "t3", "name": "Read", "input": {"file_path": "missing.txt"}}],
         "usage": usage()},
        {"content": [text("Finished.")], "usage": usage(200, 5)},
    ])
    report, code = session.run()
    assert code == 0 and report["subtype"] == "success" and report["result"] == "Finished." and report["num_turns"] == 2
    second = backend.requests[1].messages
    assert [message["role"] for message in second] == ["user", "assistant", "user"]
    assert second[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "t1", "content": "(no output)"},
        {"type": "tool_result", "tool_use_id": "t2", "content": "one"},
        {"type": "tool_result", "tool_use_id": "t3", "content": f"File does not exist: {run / 'missing.txt'}", "is_error": True},
    ]
    # The list is append-only: what the first request sent is a prefix of the second.
    assert second[:1] == backend.requests[0].messages


def test_the_report_has_the_runners_shape(tmp_path):
    session, _backend, _run = _session(tmp_path, [{"content": [text("ok")], "usage": {
        "input_tokens": 3, "output_tokens": 4, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 6}}])
    report, code = session.run()
    assert code == 0
    for key in ("type", "subtype", "is_error", "result", "num_turns", "session_id", "total_cost_usd", "duration_ms", "usage"):
        assert key in report, key
    text_report = json.dumps(report)
    assert results.player_report(text_report) == report
    assert results.session_tokens(report) == {"input": 3, "output": 4, "cache_read": 5, "cache_creation": 6, "total": 18}
    assert report["total_cost_usd"] == pytest.approx((3 * 0.10 + 4 * 0.50 + 5 * 0.01 + 6 * 0.125) / 1e6)
    unknown, _b, _r = _session(tmp_path / "u", [{"content": [text("ok")], "usage": usage()}], model="scripted")
    assert unknown.run()[0]["total_cost_usd"] is None


def test_the_transcript_reads_as_claude_code_lines(tmp_path):
    session, _backend, _run = _session(tmp_path, [
        {"id": "msg_a", "content": [{"type": "thinking", "thinking": "hm", "signature": "s1"}, bash("t1", "echo hi")], "usage": usage()},
        {"id": "msg_b", "content": [text("bye")], "usage": usage()},
    ])
    report, _code = session.run()
    lines = _lines(tmp_path / "logs" / "t.jsonl")
    assert [line["type"] for line in lines] == ["user", "assistant", "user", "assistant"]
    for line in lines:
        assert line["sessionId"] == report["session_id"] and line["uuid"] and line["timestamp"].endswith("Z")
        assert line["message"]["role"] == line["type"]
    assert [line["parentUuid"] for line in lines[1:]] == [line["uuid"] for line in lines[:-1]]
    first = lines[1]["message"]
    assert first["id"] == "msg_a" and first["model"] == "claude-haiku-5-5" and first["stop_reason"] == "tool_use"
    assert set(first["usage"]) == {"input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"}
    tool = next(block for block in first["content"] if block["type"] == "tool_use")
    assert tool["name"] == "Bash" and tool["input"]["command"] == "echo hi"
    assert lines[2]["message"]["content"] == [{"type": "tool_result", "tool_use_id": "t1", "content": "hi"}]
    header, *log = _lines(tmp_path / "logs" / "r.jsonl")
    assert header["purpose"] == "session" and header["compact_threshold"] == 800_000
    assert [entry["tool_calls"] for entry in log] == [1, 0] and all(entry["purpose"] == "turn" for entry in log)


def test_a_cut_reply_runs_no_tool_and_asks_to_go_on(tmp_path):
    session, backend, run = _session(tmp_path, [
        {"content": [{"type": "thinking", "thinking": "half", "signature": ""}, text(""), bash("t1", "touch made")],
         "stop_reason": "max_tokens", "usage": usage()},
        {"content": [text("Short now.")], "usage": usage()},
    ])
    report, code = session.run()
    assert code == 0 and report["result"] == "Short now."
    assert not (run / "made").exists()
    sent = backend.requests[1].messages
    # The unsigned thinking block and the empty text are not sent back.
    assert sent[1] == {"role": "assistant", "content": [bash("t1", "touch made")]}
    assert sent[2]["content"] == [{"type": "tool_result", "tool_use_id": "t1", "content": CUT_TOOL_NOTE, "is_error": True},
                                  text(CUT_NOTE)]


def test_a_refusal_ends_the_session_with_an_error(tmp_path):
    session, _backend, _run = _session(tmp_path, [
        {"content": [], "stop_reason": "refusal", "stop_details": {"type": "refusal", "category": "cyber"}, "usage": usage()}])
    report, code = session.run()
    assert code == 1 and report["subtype"] == "error_during_execution" and report["is_error"] is True
    assert report["error"] == "the model declined the request (stop reason refusal, category cyber)" and report["result"] == ""


def test_the_turn_cap(tmp_path):
    session, _backend, _run = _session(tmp_path, [{"content": [bash(f"t{n}", "true")], "usage": usage()} for n in range(5)], max_turns=2)
    report, code = session.run()
    assert code == 1 and report["subtype"] == "error_max_turns" and report["num_turns"] == 2
    assert report["error"] == "the session reached --max-turns 2"


def test_the_budget_stop(tmp_path):
    # Each reply costs (50000 * 0.10 + 1000 * 0.50) / 1e6 = $0.0055.
    replies = [{"content": [bash(f"t{n}", "true")], "usage": usage(50_000, 1_000)} for n in range(5)]
    session, _backend, _run = _session(tmp_path, replies, max_budget_usd=0.01)
    report, code = session.run()
    assert code == 1 and report["subtype"] == "error_max_budget_usd" and report["is_error"] is True
    assert report["num_turns"] == 2 and report["total_cost_usd"] == pytest.approx(0.011)
    assert report["error"] == "the session stopped at its budget: $0.0110 spent of $0.01 (--max-budget-usd)"
    runner = importlib.import_module("tools.eval.runner")
    assert runner.looks_rate_limited(report, "", code) is False


def record(marker: str = "step one printed its words") -> str:
    """A handoff record that passes the checks: the five headings and enough
    text under them."""
    body = {heading: f"Written for this test: {marker}. " + "Detail that a resumed session needs. " * 9
            for heading in COMPACT_HEADINGS}
    out = "\n\n".join(f"## {heading}\n{text.rstrip()}" for heading, text in body.items())
    assert len(out) >= COMPACT_MIN_CHARS
    return out


def _no_system_before_a_user(messages: list[dict[str, Any]]) -> None:
    """The API's placement rule for a mid-conversation system message: after
    a user message, never first, and last or followed by an assistant one."""
    assert messages[0]["role"] == "user"
    for index, message in enumerate(messages):
        if message["role"] == "system":
            assert messages[index - 1]["role"] == "user"
            assert index == len(messages) - 1 or messages[index + 1]["role"] == "assistant"


def test_compaction_at_a_small_context_limit(tmp_path):
    good = record()
    replies = [
        {"content": [{"type": "thinking", "thinking": "plan", "signature": "s1"}, bash("t1", "echo step one")], "usage": usage(900)},
        {"content": [{"type": "thinking", "thinking": "recall", "signature": "s2"}, text(good)], "usage": usage(800, 50)},
        {"content": [bash("t2", "echo step two")], "usage": usage(300)},
        {"content": [text("Done.")], "usage": usage(400)},
    ]
    session, backend, _run = _session(tmp_path, replies, context_limit=1000)
    report, code = session.run()
    assert code == 0 and report["result"] == "Done."
    assert (report["compactions"], report["summaries_rejected"], report["compaction_fallbacks"]) == (1, 0, 0)
    compaction = backend.requests[1]
    assert compaction.purpose == "compaction" and compaction.tool_choice == {"type": "none"}
    assert compaction.tools == backend.requests[0].tools and compaction.system == backend.requests[0].system
    assert compaction.messages[-1] == {"role": "user", "content": [text(COMPACT_REQUEST)]}
    for heading in COMPACT_HEADINGS:
        assert f"## {heading}\n" in COMPACT_REQUEST
    assert "not a record of your private reasoning" in COMPACT_REQUEST
    after = backend.requests[2].messages
    assert after == [
        {"role": "user", "content": [text("Do the task.")]},
        {"role": "user", "content": [text(f"{COMPACT_PREAMBLE}\n\n{good}\n\n{COMPACT_RESUME}")]},
    ]
    # No thinking block crosses the boundary, neither the turns' nor the record's.
    assert "thinking" not in json.dumps(after)
    assert report["num_turns"] == 3
    lines = _lines(tmp_path / "logs" / "t.jsonl")
    boundary = [line for line in lines if line["type"] == "system"]
    assert len(boundary) == 1 and boundary[0]["subtype"] == "compact_boundary"
    assert boundary[0]["compactMetadata"] == {"trigger": "auto", "preTokens": 900, "summaryAttempts": 1, "fallback": False}
    carried = lines[lines.index(boundary[0]) + 1]
    assert carried["isCompactSummary"] is True and carried["message"]["content"] == after[1]["content"]
    log = _lines(tmp_path / "logs" / "r.jsonl")
    assert [entry["purpose"] for entry in log] == ["session", "turn", "compaction", "turn", "turn"]
    assert (log[0]["context_limit"], log[0]["compact_threshold"]) == (1000, 800)
    assert {key: log[2][key] for key in ("attempt", "rejected", "outcome", "compactions", "summaries_rejected",
                                         "compaction_fallbacks")} == {
        "attempt": 1, "rejected": None, "outcome": "summary", "compactions": 1, "summaries_rejected": 0,
        "compaction_fallbacks": 0}
    assert "attempt" not in log[1] and "attempt" not in log[3]


def test_a_refused_record_then_a_good_retry(tmp_path):
    good = record("the retry")
    replies = [
        {"content": [bash("t1", "echo step one")], "usage": usage(900)},
        {"content": [text("I'm sorry, but I can't provide a summary of my reasoning.")], "usage": usage(800, 20)},
        {"content": [text(good)], "usage": usage(820, 400)},
        {"content": [bash("t2", "echo step two")], "usage": usage(300)},
        {"content": [text("Done.")], "usage": usage(400)},
    ]
    session, backend, _run = _session(tmp_path, replies, context_limit=1000, budget_notice=True)
    report, code = session.run()
    assert code == 0 and report["result"] == "Done."
    assert (report["compactions"], report["summaries_rejected"], report["compaction_fallbacks"]) == (1, 1, 0)
    first_try, retry = backend.requests[1], backend.requests[2]
    assert first_try.purpose == retry.purpose == "compaction"
    # The retry resends the same history, without the refused reply, and the
    # request with the reason and the added instruction.
    assert retry.messages[:-1] == first_try.messages[:-1]
    reason = "it opened by declining instead of giving the record"
    assert retry.messages[-1] == {"role": "user", "content": [
        text(f"{COMPACT_REQUEST}\n\n{COMPACT_RETRY.format(reason=reason)}")]}
    # The compaction request follows the tool results, never a notice.
    assert first_try.messages[-2]["role"] == "user" and first_try.messages[-2]["content"][0]["type"] == "tool_result"
    for request in backend.requests:
        _no_system_before_a_user(request.messages)
    after = backend.requests[3].messages
    assert after[:2] == [
        {"role": "user", "content": [text("Do the task.")]},
        {"role": "user", "content": [text(f"{COMPACT_PREAMBLE}\n\n{good}\n\n{COMPACT_RESUME}")]},
    ]
    assert after[2]["role"] == "system" and len(after) == 3 and "sorry" not in json.dumps(after).lower()
    log = _lines(tmp_path / "logs" / "r.jsonl")
    compactions = [entry for entry in log if entry["purpose"] == "compaction"]
    assert [(entry["attempt"], entry["outcome"], entry["rejected"]) for entry in compactions] == [
        (1, "retry", reason), (2, "summary", None)]
    assert [(entry["compactions"], entry["summaries_rejected"]) for entry in compactions] == [(0, 1), (1, 1)]


def test_two_rejected_records_fall_back_to_the_prompt_and_a_note(tmp_path):
    replies = [
        {"content": [bash("t1", "echo step one")], "usage": usage(900)},
        {"content": [text("Summary: step one printed its words.")], "usage": usage(800, 20)},
        {"content": [], "stop_reason": "refusal", "usage": usage(820, 5)},
        {"content": [bash("t2", "echo step two")], "usage": usage(300)},
        {"content": [text("Done.")], "usage": usage(400)},
    ]
    session, backend, _run = _session(tmp_path, replies, context_limit=1000)
    report, code = session.run()
    assert code == 0 and report["result"] == "Done."
    assert (report["compactions"], report["summaries_rejected"], report["compaction_fallbacks"]) == (1, 2, 1)
    short = "it was 36 characters long, too short to resume from"
    assert backend.requests[2].messages[-1]["content"][0]["text"].endswith(COMPACT_RETRY.format(reason=short))
    note = COMPACT_FALLBACK.format(transcript=tmp_path / "logs" / "t.jsonl")
    assert backend.requests[3].messages == [
        {"role": "user", "content": [text("Do the task.")]},
        {"role": "user", "content": [text(note)]},
    ]
    assert "could not be summarised" in note and str(tmp_path / "logs" / "t.jsonl") in note
    assert "re-read your own notes" in note and "Summary: step one" not in json.dumps(backend.requests[3].messages)
    lines = _lines(tmp_path / "logs" / "t.jsonl")
    boundary = next(line for line in lines if line["type"] == "system")
    assert boundary["compactMetadata"] == {"trigger": "auto", "preTokens": 900, "summaryAttempts": 2, "fallback": True}
    log = _lines(tmp_path / "logs" / "r.jsonl")
    compactions = [entry for entry in log if entry["purpose"] == "compaction"]
    assert [(entry["outcome"], entry["rejected"]) for entry in compactions] == [
        ("retry", short), ("fallback", "the reply was declined (stop reason refusal)")]
    assert (compactions[-1]["compactions"], compactions[-1]["summaries_rejected"], compactions[-1]["compaction_fallbacks"]) == (1, 2, 1)


def test_what_makes_a_record_unusable():
    good = record()
    assert summary_problem(good, "end_turn") is None
    assert summary_problem(good.replace("## Work done", "**Work done**"), "end_turn") is None
    assert summary_problem(good.replace("## Current state", "### CURRENT STATE"), "end_turn") is None
    assert summary_problem(good, "refusal") == "the reply was declined (stop reason refusal)"
    assert summary_problem("", "end_turn") == "it was empty"
    for opening in ("I can't share that.", "Sorry, no.", "I\u2019m not able to do this.", "Unfortunately this is private.",
                    "I cannot write that record", "## I won't"):
        assert summary_problem(f"{opening}\n\n{good}", "end_turn") == "it opened by declining instead of giving the record"
    assert summary_problem(good[:1000], "end_turn") == "it was 1,000 characters long, too short to resume from"
    without = good.replace("## Files written", "## Files").replace("## Next step", "## Then")
    assert summary_problem(without, "end_turn") == "it lacked the heading(s) Files written, Next step"


def test_the_budget_notice_its_place_its_text_and_its_bytes(tmp_path):
    # Each reply costs (50000 * 0.10 + 1000 * 0.50) / 1e6 = $0.0055.
    replies = [
        {"content": [bash("t1", "echo one")], "usage": usage(50_000, 1_000)},
        {"content": [text("Pausing.")], "usage": usage(50_000, 1_000)},
        {"content": [text("")], "stop_reason": "max_tokens", "usage": usage(50_000, 1_000)},
        {"content": [bash("t2", "echo two")], "usage": usage(50_000, 1_000)},
        {"content": [text("Done.")], "usage": usage(50_000, 1_000)},
    ]
    hook = tmp_path / "hold.py"
    hook.write_text(
        "import json, pathlib, sys\n"
        f"marker = pathlib.Path({str(tmp_path / 'held')!r})\n"
        "if marker.exists():\n    sys.exit(0)\n"
        "marker.write_text('x')\n"
        "print(json.dumps({'decision': 'block', 'reason': 'keep going'}))\n"
    )
    session, backend, _run = _session(tmp_path, replies, stop=[f"{sys.executable} {hook}"], max_budget_usd=15,
                                      budget_notice=True)
    report, code = session.run()
    assert code == 0 and report["result"] == "Done." and report["budget_notice"] is True
    sent = [request.messages for request in backend.requests]
    first = sent[0]
    assert [message["role"] for message in first] == ["user", "system"]
    assert first[1] == {"role": "system", "content": [text(
        f"{NOTICE_LABEL} $0.00 spent of the $15.00 budget, $15.00 left. Context limit 1,000,000 tokens. "
        "When the context fills, earlier turns are condensed automatically and the session goes on.")]}
    assert sent[1][3]["content"][0]["type"] == "tool_result"
    assert sent[1][4] == {"role": "system", "content": [text(
        f"{NOTICE_LABEL} $0.01 spent of the $15.00 budget, $14.99 left. Context in use: about 50,000 of "
        "1,000,000 tokens. When the context fills, earlier turns are condensed automatically and the session goes on.")]}
    # After the Stop hook's feedback too.
    assert sent[2][-2]["content"][0]["text"].startswith("Stop hook feedback") and sent[2][-1]["role"] == "system"
    # A reply with nothing to send back takes its notice with it; the cut note
    # gets a fresh one.
    assert sent[3][-2] == {"role": "user", "content": [text(CUT_NOTE)]} and sent[3][-1]["role"] == "system"
    assert "$0.02 spent" in sent[3][-1]["content"][0]["text"]
    assert sent[3][:len(sent[2]) - 1] == sent[2][:-1]
    # Every other request extends the one before it unchanged, byte for byte.
    for earlier, later in ((sent[0], sent[1]), (sent[1], sent[2]), (sent[3], sent[4])):
        assert json.dumps(later[:len(earlier)]) == json.dumps(earlier)
    for messages in sent:
        _no_system_before_a_user(messages)
    notices = [message for message in sent[-1] if message["role"] == "system"]
    assert len(notices) == 4 and all(message["content"][0]["text"].startswith(NOTICE_LABEL) for message in notices)
    # On the wire: a system-role message after the user one, the moving
    # breakpoint on it.
    body = backends.anthropic_body(backend.requests[1])
    assert [message["role"] for message in body["messages"]] == ["user", "system", "assistant", "user", "system"]
    assert body["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert json.dumps(body).count('"cache_control"') == 2
    # The transcript: harness lines, never user lines.
    lines = _lines(tmp_path / "logs" / "t.jsonl")
    harness = [line for line in lines if line.get("subtype") == "harness_notice"]
    assert len(harness) == 5 and all(line["type"] == "system" and line["message"]["role"] == "system" for line in harness)
    assert harness[0]["content"] == first[1]["content"][0]["text"]
    assert not any(NOTICE_LABEL in json.dumps(line) for line in lines if line["type"] == "user")
    header = _lines(tmp_path / "logs" / "r.jsonl")[0]
    assert (header["budget_notice"], header["persistence_note"]) == (True, False)


def test_the_notice_without_a_cap_or_a_price(tmp_path):
    for name, options in (("nocap", {}), ("unpriced", {"model": "scripted", "max_budget_usd": 15})):
        session, backend, _run = _session(tmp_path / name, [{"content": [text("ok")], "usage": usage()}],
                                          budget_notice=True, context_limit=200_000, **options)
        session.run()
        notice = backend.requests[0].messages[1]["content"][0]["text"]
        assert notice == (f"{NOTICE_LABEL} Context limit 200,000 tokens. When the context fills, earlier turns "
                          "are condensed automatically and the session goes on.")
    off, backend, _run = _session(tmp_path / "off", [{"content": [bash("t1", "true")], "usage": usage()},
                                                      {"content": [text("ok")], "usage": usage()}], max_budget_usd=15)
    report, _code = off.run()
    assert all(message["role"] != "system" for request in backend.requests for message in request.messages)
    assert (report["budget_notice"], report["persistence_note"]) == (False, False)


def test_the_persistence_note_in_the_system_prompt(tmp_path):
    with_note, _b, _r = _session(tmp_path / "on", [{"content": [text("ok")], "usage": usage()}], persistence_note=True)
    without, _b2, _r2 = _session(tmp_path / "off", [{"content": [text("ok")], "usage": usage()}])
    assert PERSISTENCE_NOTE in with_note.system and PERSISTENCE_NOTE not in without.system
    assert with_note.system.replace(f"{PERSISTENCE_NOTE}\n\n", "").replace(str(with_note.workspace.root), "R") == \
        without.system.replace(str(without.workspace.root), "R")
    assert 100 <= len(PERSISTENCE_NOTE.split()) <= 150
    lowered = PERSISTENCE_NOTE.lower()
    for word in ("assay", "world", "game", "gate", "level", "action", "notes.md", "stop hook"):
        assert word not in lowered, word
    report, _code = with_note.run()
    assert report["persistence_note"] is True
    assert loop.system_prompt(Path("/x"), "/bin/zsh") == loop.system_prompt(Path("/x"), "/bin/zsh", persistence_note=False)


def test_a_stop_hook_that_blocks_once_then_allows(tmp_path):
    hook = tmp_path / "hook.py"
    seen = tmp_path / "seen.jsonl"
    hook.write_text(
        "import json, sys, pathlib\n"
        "payload = json.load(sys.stdin)\n"
        f"seen = pathlib.Path({str(seen)!r})\n"
        "with seen.open('a') as handle: handle.write(json.dumps(payload) + '\\n')\n"
        "if len(seen.read_text().splitlines()) == 1:\n"
        "    print(json.dumps({'decision': 'block', 'reason': 'Run the check first.'}))\n"
    )
    command = f"{sys.executable} {hook}"
    session, backend, run = _session(tmp_path, [
        {"content": [text("I think I am done.")], "usage": usage()},
        {"content": [bash("t1", "echo fixed")], "usage": usage()},
        {"content": [text("Now done.")], "usage": usage()},
    ], stop=[command])
    report, code = session.run()
    assert code == 0 and report["result"] == "Now done." and report["num_turns"] == 3
    payloads = _lines(seen)
    assert [payload["stop_hook_active"] for payload in payloads] == [False, True]
    assert payloads[0]["hook_event_name"] == "Stop" and payloads[0]["cwd"] == str(run)
    assert payloads[0]["session_id"] == report["session_id"]
    assert payloads[0]["transcript_path"] == str(tmp_path / "logs" / "t.jsonl")
    assert payloads[0]["last_assistant_message"] == "I think I am done."
    assert backend.requests[1].messages[-1] == {"role": "user", "content": [text(f"Stop hook feedback:\n[{command}]: Run the check first.")]}
    # The comparison mode's reader counts it, as it counts Claude Code's.
    transcript = (tmp_path / "logs" / "t.jsonl").read_text()
    feedback = [line for line in transcript.splitlines() if "Stop hook feedback" in line]
    assert len(feedback) == 1 and json.loads(feedback[0])["isMeta"] is True


def test_a_stop_hook_that_blocks_by_exit_status_two_and_the_continuation_cap(tmp_path, monkeypatch):
    replies = [{"content": [text(f"stop {n}")], "usage": usage()} for n in range(12)]
    session, backend, _run = _session(tmp_path, replies, stop=["echo keep going >&2; exit 2"])
    report, code = session.run()
    # Eight continuations, then the ninth block is overridden.
    assert code == 0 and report["num_turns"] == 9 and report["result"] == "stop 8"
    assert backend.requests[1].messages[-1]["content"] == [text("Stop hook feedback:\n[echo keep going >&2; exit 2]: keep going")]
    monkeypatch.setenv("CLAUDE_CODE_STOP_HOOK_BLOCK_CAP", "2")
    capped, _b, _r = _session(tmp_path / "two", replies, stop=["exit 2"])
    assert capped.run()[0]["num_turns"] == 3


def test_a_tool_call_resets_the_continuation_count(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_STOP_HOOK_BLOCK_CAP", "1")
    replies = [
        {"content": [text("stop a")], "usage": usage()},
        {"content": [bash("t1", "true")], "usage": usage()},
        {"content": [text("stop b")], "usage": usage()},
        {"content": [text("stop c")], "usage": usage()},
    ]
    session, _backend, _run = _session(tmp_path, replies, stop=["exit 2"])
    assert session.run()[0]["result"] == "stop c"


def test_a_pre_tool_use_hook_can_refuse_a_call(tmp_path):
    session, backend, run = _session(tmp_path, [
        {"content": [bash("t1", "touch nope"), {"type": "tool_use", "id": "t2", "name": "Glob", "input": {"pattern": "*"}}], "usage": usage()},
        {"content": [text("ok")], "usage": usage()},
    ], pre=[("Bash", "echo 'no shell here' >&2; exit 2")])
    session.run()
    assert not (run / "nope").exists()
    returned = backend.requests[1].messages[-1]["content"]
    assert returned[0] == {"type": "tool_result", "tool_use_id": "t1", "content": "PreToolUse:Bash hook error: no shell here", "is_error": True}
    assert returned[1]["tool_use_id"] == "t2" and "is_error" not in returned[1]


def test_the_real_stop_gate_on_a_run_directory(tmp_path):
    """hooks/stop_gate.py as the 1.5.1 session mode installs it (its Stop
    entry in the run directory's settings, its state file named by
    ASSAY_STOP_GATE), on a run whose journal is short of WIN: the gate blocks
    the first stop with its own reason; after the run reaches WIN the stop is
    allowed. The batch runner of 1.5.1 installs no gate; this shows the loop
    keeps Claude Code's Stop protocol for the mode that does."""
    run = tmp_path / "run"
    store = run / ".assay"
    store.mkdir(parents=True)
    events = [{"id": 0, "action": "START", "counts_action": False, "state": "NOT_FINISHED"},
              {"id": 1, "action": "INC", "counts_action": True, "state": "NOT_FINISHED"}]
    (store / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events))
    (store / "registry.json").write_text(json.dumps({"actions": [], "budget": {"actions": 10}}))
    (store / "activity.jsonl").write_text("")
    gate = eval_session.load_gate()
    state = tmp_path / "gate.json"
    state.write_text(json.dumps({
        "version": gate.STATE_VERSION,
        "launch": {"session": 1, "at": "2026-12-07T00:00:00+00:00", "activity": 0, "declarations": 0, "paid": 1},
        "blocks": 0, "paid_at_last_block": None, "decisions": [],
    }))
    command = shlex.join([sys.executable, str(eval_session.GATE_SCRIPT), "--run-dir", str(run)])
    _settings(run, [command])
    win = {"id": 2, "action": "INC", "counts_action": True, "state": "WIN"}
    replies = [
        {"content": [text("Stopping here.")], "usage": usage()},
        {"content": [bash("t1", f"echo '{json.dumps(win)}' >> .assay/events.jsonl")], "usage": usage()},
        {"content": [text("WIN reached.")], "usage": usage()},
    ]
    session, backend, _run = _session(tmp_path, replies)
    os.environ[gate.STATE_VARIABLE] = str(state)
    try:
        report, code = session.run()
    finally:
        del os.environ[gate.STATE_VARIABLE]
    assert code == 0 and report["result"] == "WIN reached." and report["num_turns"] == 3
    feedback = backend.requests[1].messages[-1]["content"][0]["text"]
    assert feedback.startswith(f"Stop hook feedback:\n[{command}]: ")
    decisions = json.loads(state.read_text())["decisions"]
    assert [decision["allow"] for decision in decisions] == [False, True]


def test_no_settings_file_means_no_hooks(tmp_path):
    """The run directories of the basis passes had no .claude directory, and
    the 1.5.1 batch runner writes none: the loop runs no hook, a reply with no
    tool call ends the session at once, and nothing is written into the run
    directory's settings."""
    session, backend, run = _session(tmp_path, [
        {"content": [bash("t1", "echo one")], "usage": usage()},
        {"content": [text("Done for now.")], "usage": usage()},
    ])
    report, code = session.run()
    assert code == 0 and report["result"] == "Done for now." and report["num_turns"] == 2
    assert len(backend.requests) == 2
    assert not (run / ".claude").exists()


def test_the_command_line_validates_before_any_request(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    env = {**os.environ, "ASSAY_PYTHON": sys.executable}

    def loop(*args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(LOOP), *args], cwd=run, input=stdin, capture_output=True, text=True, timeout=60, env=env)

    script = tmp_path / "s.json"
    script.write_text(json.dumps([{"content": [text("from stdin")]}]))
    assert loop("--backend", "scripted", "--script", str(script)).stderr == "ERROR | no prompt: give -p TEXT or the prompt on stdin\n"
    inside = loop("--backend", "scripted", "--script", str(script), "-p", "x", "--transcript", str(run / "t.jsonl"))
    assert inside.returncode == 2 and inside.stderr == f"ERROR | --transcript {run / 't.jsonl'} lies inside the working directory {run}; give a path outside it\n"
    assert loop("--backend", "scripted", "--script", str(script), "-p", "x", "--max-turns", "0").stderr == "ERROR | --max-turns must be a positive number, not 0\n"
    done = loop("--backend", "scripted", "--script", str(script), "--output-format", "json", stdin="the prompt on stdin")
    assert done.returncode == 0 and json.loads(done.stdout)["result"] == "from stdin"
    text_mode = loop("--backend", "scripted", "--script", str(script), "-p", "x")
    assert text_mode.stdout == "from stdin\n"
    assert loop("--version").stdout == "assay-loop 0.1.0\n"
    module = subprocess.run([sys.executable, "-m", "assay_loop", "--version"], cwd=run, capture_output=True, text=True,
                            timeout=60, env={**env, "PYTHONPATH": str(REPO / "src")})
    assert module.stdout == "assay-loop 0.1.0\n"


def test_the_kernels_pre_tool_use_hook_under_the_loop(tmp_path):
    """`assay hooks install` on the run directory, then a session whose calls
    write under .assay and remove it: the real hooks/pre_tool_use.py refuses
    both through the loop, and an ordinary write goes through."""
    run = tmp_path / "run"
    run.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "ASSAY"}
    installed = subprocess.run(
        [sys.executable, str(REPO / "src" / "assay_cli.py"), "--run-dir", str(run), "hooks", "install",
         "--policy", str(tmp_path / "operator" / "policy.json")],
        capture_output=True, text=True, timeout=180, env=env,
    )
    assert installed.returncode == 0, installed.stderr
    (run / ".assay").mkdir(exist_ok=True)
    session, backend, _run = _session(tmp_path, [
        {"content": [
            {"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": str(run / ".assay" / "x.json"), "content": "{}"}},
            bash("b1", "rm -rf .assay"),
            {"type": "tool_use", "id": "w2", "name": "Write", "input": {"file_path": str(run / "mine.txt"), "content": "ok\n"}},
        ], "usage": usage()},
        {"content": [text("done")], "usage": usage()},
    ])
    session.run()
    returned = backend.requests[1].messages[-1]["content"]
    assert [result.get("is_error", False) for result in returned] == [True, True, False]
    assert str(returned[0]["content"]).startswith("PreToolUse:Write hook error: HOOK | REFUSED | ")
    assert str(returned[1]["content"]).startswith("PreToolUse:Bash hook error: HOOK | REFUSED | ")
    assert (run / ".assay").is_dir() and not (run / ".assay" / "x.json").exists()
    assert (run / "mine.txt").read_text() == "ok\n"
