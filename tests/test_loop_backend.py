"""The player loop's Anthropic backend against a local stub of the Messages
API (http.server in a thread, streaming server-sent events): the request's
shape (model, tools, system, adaptive thinking with its display, effort in
output_config, no sampling parameter, the two cache breakpoints), thinking
blocks passed back unchanged, a 429 with retry-after then success, the
retries running out in words the batch runner reads as a usage limit, usage
and cost summed into the report, and the key in no transcript, request log
or report. No real API is called."""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from assay_loop import backends, loop, prices
from assay_loop.backends import AnthropicBackend, BackendError, Request, StreamError, assemble_stream, server_sent_events

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
runner = importlib.import_module("tools.eval.runner")
LOOP = REPO / "bin" / "assay-loop"
KEY = "sk-ant-test-key-that-must-never-be-written-0123456789"


def sse(message: dict[str, Any]) -> bytes:
    """A complete message as the Messages API streams it."""
    usage = dict(message.get("usage") or {})
    start = {**{k: v for k, v in message.items() if k not in ("content", "stop_reason")},
             "content": [], "stop_reason": None, "usage": {**usage, "output_tokens": 1}}
    events: list[tuple[str, dict[str, Any]]] = [("message_start", {"type": "message_start", "message": start}),
                                                ("ping", {"type": "ping"})]
    for index, block in enumerate(message["content"]):
        kind = block["type"]
        if kind == "text":
            events.append(("content_block_start", {"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}}))
            half = len(block["text"]) // 2
            for piece in (block["text"][:half], block["text"][half:]):
                events.append(("content_block_delta", {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": piece}}))
        elif kind == "thinking":
            events.append(("content_block_start", {"type": "content_block_start", "index": index, "content_block": {"type": "thinking", "thinking": "", "signature": ""}}))
            events.append(("content_block_delta", {"type": "content_block_delta", "index": index, "delta": {"type": "thinking_delta", "thinking": block["thinking"]}}))
            events.append(("content_block_delta", {"type": "content_block_delta", "index": index, "delta": {"type": "signature_delta", "signature": block["signature"]}}))
        elif kind == "tool_use":
            events.append(("content_block_start", {"type": "content_block_start", "index": index, "content_block": {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}}))
            text = json.dumps(block["input"])
            for piece in (text[:5], text[5:]):
                events.append(("content_block_delta", {"type": "content_block_delta", "index": index, "delta": {"type": "input_json_delta", "partial_json": piece}}))
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    events.append(("message_delta", {"type": "message_delta", "delta": {"stop_reason": message["stop_reason"], "stop_sequence": None},
                                     "usage": {"output_tokens": usage.get("output_tokens", 0)}}))
    events.append(("message_stop", {"type": "message_stop"}))
    return b"".join(f"event: {name}\ndata: {json.dumps(data)}\n\n".encode() for name, data in events)


class Stub:
    """A Messages API stand-in: each POST takes the next planned answer, an
    `(status, headers, body)` triple or a message dict to stream; a triple
    whose body is a message streams it with those headers."""

    def __init__(self, plan: list[Any]):
        self.plan = list(plan)
        self.requests: list[dict[str, Any]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - http.server's name
                length = int(self.headers.get("content-length", 0))
                body = json.loads(self.rfile.read(length))
                stub.requests.append({"path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})
                answer = stub.plan.pop(0) if len(stub.plan) > 1 else stub.plan[0]
                extra: dict[str, str] = {}
                if isinstance(answer, tuple) and answer[2].get("type") == "message":
                    _, extra, answer = answer
                if isinstance(answer, tuple):
                    status, headers, payload = answer
                    data = json.dumps(payload).encode()
                    self.send_response(status)
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                data = sse(answer)
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("request-id", "req_stub")
                for name, value in extra.items():
                    self.send_header(name, value)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> Stub:
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


def _message(content: list[dict[str, Any]], stop: str, usage: dict[str, int], ident: str = "msg_1") -> dict[str, Any]:
    return {"id": ident, "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": content,
            "stop_reason": stop, "usage": usage}


RATE_LIMITED = (429, {"retry-after": "2"}, {"type": "error", "error": {"type": "rate_limit_error", "message": "Number of request tokens has exceeded your per-minute rate limit"}})
THINKING = {"type": "thinking", "thinking": "Look first, then act.", "signature": "c2lnbmF0dXJlLW9uZQ=="}
TOOL = {"type": "tool_use", "id": "toolu_01", "name": "Bash", "input": {"command": "echo hi", "description": "say hi"}}
FIRST = _message([THINKING, {"type": "text", "text": "Checking."}, TOOL], "tool_use",
                 {"input_tokens": 1200, "output_tokens": 300, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 2400})
SECOND = _message([{"type": "text", "text": "All done: hi."}], "end_turn",
                  {"input_tokens": 50, "output_tokens": 20, "cache_read_input_tokens": 3600, "cache_creation_input_tokens": 400}, "msg_2")


def _run_loop(run: Path, url: str, *args: str, key: str | None = KEY) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
    env["ANTHROPIC_BASE_URL"] = url
    if key is not None:
        env["ANTHROPIC_API_KEY"] = key
    env["ASSAY_PYTHON"] = sys.executable
    return subprocess.run([str(LOOP), *args], cwd=run, env=env, capture_output=True, text=True, timeout=120)


def test_a_session_against_the_stub(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    state = tmp_path / "state"
    with Stub([RATE_LIMITED[:1] + ({"retry-after": "0"},) + RATE_LIMITED[2:], FIRST, SECOND]) as stub:
        done = _run_loop(
            run, stub.url, "--model", "claude-haiku-5-5", "-p", "Say hi with Bash.", "--output-format", "json",
            "--effort", "medium", "--thinking-display", "summarized", "--max-budget-usd", "15",
            "--transcript", str(state / "t.jsonl"), "--request-log", str(state / "r.jsonl"),
        )
    assert done.returncode == 0, done.stderr
    report = json.loads(done.stdout)
    # The 429, then two turns.
    assert len(stub.requests) == 3
    first = stub.requests[1]
    assert first["path"] == "/v1/messages"
    assert first["headers"]["anthropic-version"] == "2026-10-21" and first["headers"]["x-api-key"] == KEY
    body = first["body"]
    assert body["model"] == "claude-haiku-5-5" and body["stream"] is True and body["max_tokens"] == 64000
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert body["output_config"] == {"effort": "medium"}
    for absent in ("temperature", "top_p", "top_k", "tool_choice"):
        assert absent not in body
    assert "budget_tokens" not in json.dumps(body)
    assert [tool["name"] for tool in body["tools"]] == ["Bash", "Read", "Glob", "Grep", "Write", "Edit"]
    assert body["system"] == [{"type": "text", "text": body["system"][0]["text"], "cache_control": {"type": "ephemeral"}}]
    assert str(run) in body["system"][0]["text"]
    for word in ("ASSAY", "assay", "game", "world"):
        assert word not in body["system"][0]["text"]
    assert body["messages"] == [{"role": "user", "content": [
        {"type": "text", "text": "Say hi with Bash.", "cache_control": {"type": "ephemeral"}}]}]
    # The second turn: the reply passed back unchanged, the tool result after
    # it, the moving breakpoint on the last block and nowhere else in messages.
    second = stub.requests[2]["body"]
    assert second["messages"][1] == {"role": "assistant", "content": FIRST["content"]}
    assert second["messages"][2] == {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "toolu_01", "content": "hi", "cache_control": {"type": "ephemeral"}}]}
    assert second["messages"][0] == {"role": "user", "content": [{"type": "text", "text": "Say hi with Bash."}]}
    breakpoints = json.dumps(second).count('"cache_control"')
    assert breakpoints == 2 and second["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert second["tools"] == body["tools"] and second["system"] == body["system"]
    # The report: the runner's shape, usage summed, the cost from the list prices.
    assert report["type"] == "result" and report["subtype"] == "success" and report["is_error"] is False
    assert report["result"] == "All done: hi." and report["num_turns"] == 2
    assert report["usage"] == {"input_tokens": 1250, "output_tokens": 320, "cache_read_input_tokens": 3600,
                               "cache_creation_input_tokens": 2800}
    expected = (prices.cost("claude-haiku-5-5", FIRST["usage"]) or 0) + (prices.cost("claude-haiku-5-5", SECOND["usage"]) or 0)
    assert report["total_cost_usd"] == pytest.approx(expected) and expected > 0
    assert report["total_cost_usd"] == pytest.approx((1250 * 0.10 + 320 * 0.50 + 3600 * 0.01 + 2800 * 0.125) / 1e6)
    results = importlib.import_module("tools.eval.results")
    assert results.player_report(done.stdout) == report
    assert results.session_tokens(report) == {"input": 1250, "output": 320, "cache_read": 3600, "cache_creation": 2800, "total": 7970}
    # The request log: the header with the limit, then one line per request,
    # the 429's retry counted.
    header, *log = [json.loads(line) for line in (state / "r.jsonl").read_text().splitlines()]
    assert {key: header[key] for key in ("purpose", "session_id", "model", "context_limit", "compact_threshold")} == {
        "purpose": "session", "session_id": report["session_id"], "model": "claude-haiku-5-5",
        "context_limit": 1_000_000, "compact_threshold": 800_000}
    assert [(entry["purpose"], entry["status"], entry["retries"], entry["stop_reason"], entry["tool_calls"]) for entry in log] == [
        ("turn", 200, 1, "tool_use", 1), ("turn", 200, 0, "end_turn", 0)]
    assert log[0]["cache_creation_input_tokens"] == 2400 and log[0]["request_id"] == "req_stub"
    assert log[0]["request_bytes"] > 0 and log[0]["image_parts"] == 0
    # The key nowhere: not in the logs, the report or the stderr.
    for text in ((state / "t.jsonl").read_text(), (state / "r.jsonl").read_text(), done.stdout, done.stderr):
        assert KEY not in text


def test_the_notice_and_the_note_on_the_wire(tmp_path):
    """Both flags through the command line against the stub: the persistence
    paragraph in the one system block, the notice a system-role message after
    the user one, the moving breakpoint on it, and the first notice sent again
    unchanged (its breakpoint gone) in the second request."""
    run = tmp_path / "run"
    run.mkdir()
    state = tmp_path / "state"
    with Stub([FIRST, SECOND]) as stub:
        done = _run_loop(
            run, stub.url, "--model", "claude-haiku-5-5", "-p", "Say hi with Bash.", "--output-format", "json",
            "--max-budget-usd", "15", "--budget-notice", "--persistence-note",
            "--transcript", str(state / "t.jsonl"), "--request-log", str(state / "r.jsonl"),
        )
    assert done.returncode == 0, done.stderr
    report = json.loads(done.stdout)
    assert (report["budget_notice"], report["persistence_note"]) == (True, True)
    first, second = (request["body"] for request in stub.requests)
    assert len(first["system"]) == 1 and loop.PERSISTENCE_NOTE in first["system"][0]["text"]
    assert [message["role"] for message in first["messages"]] == ["user", "system"]
    notice = first["messages"][1]["content"]
    assert len(notice) == 1 and notice[0]["text"].startswith(loop.NOTICE_LABEL)
    assert notice[0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in first["messages"][0]["content"][0]
    assert [message["role"] for message in second["messages"]] == ["user", "system", "assistant", "user", "system"]
    assert second["messages"][1]["content"] == [{"type": "text", "text": notice[0]["text"]}]
    assert second["messages"][4]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert json.dumps(first).count('"cache_control"') == json.dumps(second).count('"cache_control"') == 2
    assert "$15.00 budget" in second["messages"][4]["content"][0]["text"]
    header = json.loads((state / "r.jsonl").read_text().splitlines()[0])
    assert (header["budget_notice"], header["persistence_note"]) == (True, True)


def test_the_tools_never_see_the_key(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    probe = _message([{"type": "tool_use", "id": "toolu_k", "name": "Bash", "input": {"command": "env"}}], "tool_use",
                     {"input_tokens": 10, "output_tokens": 5})
    with Stub([probe, SECOND]) as stub:
        done = _run_loop(run, stub.url, "--model", "claude-haiku-5-5", "-p", "Show the environment.",
                         "--output-format", "json", "--transcript", str(tmp_path / "t.jsonl"))
    assert done.returncode == 0, done.stderr
    shown = json.dumps(stub.requests[1]["body"]["messages"][2])
    assert "ANTHROPIC_BASE_URL" in shown and KEY not in shown and KEY not in (tmp_path / "t.jsonl").read_text()


def test_retries_honour_retry_after_and_back_off_with_jitter():
    slept: list[float] = []
    with Stub([RATE_LIMITED, SECOND]) as stub:
        backend = AnthropicBackend(api_key=KEY, base_url=stub.url, sleep=slept.append, jitter=lambda: 0.5)
        reply = backend.complete(Request(model="claude-haiku-5-5", system="s", tools=[], messages=[
            {"role": "user", "content": [{"type": "text", "text": "hi"}]}], max_tokens=100))
    assert slept == [2.0] and reply.exchange.retries == 1 and reply.content == SECOND["content"]
    assert backend.delay(0, None) == 0.75 and backend.delay(3, None) == 6.0 and backend.delay(10, None) == 45.0


def test_exhausted_retries_read_as_a_usage_limit_to_the_runner(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    overloaded = (529, {"retry-after": "0"}, {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    with Stub([overloaded]) as stub:
        done = _run_loop(run, stub.url, "--model", "claude-haiku-5-5", "-p", "hi", "--output-format", "json")
    assert done.returncode == 1
    report = json.loads(done.stdout)
    assert len(stub.requests) == 11
    assert report["subtype"] == "error_during_execution" and report["is_error"] is True and report["result"] == ""
    assert report["error"] == ("API Error: 529 overloaded_error: Overloaded (after 10 retries; the API kept refusing: "
                               "rate limit, overload or network)")
    assert report["api_error_status"] == 529 and report["num_turns"] == 0
    assert runner.looks_rate_limited(report, done.stderr, done.returncode) is True
    server = (500, {"retry-after": "0"}, {"type": "error", "error": {"type": "api_error", "message": "Internal server error"}})
    with Stub([server]) as stub:
        failed = _run_loop(run, stub.url, "--model", "claude-haiku-5-5", "-p", "hi", "--output-format", "json")
    assert runner.looks_rate_limited(json.loads(failed.stdout), failed.stderr, failed.returncode) is True


def test_a_long_retry_after_ends_the_retries_at_once_and_a_400_is_not_retried(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    capped = (429, {"retry-after": "3600"}, {"type": "error", "error": {"type": "rate_limit_error", "message": "spend cap"}})
    with Stub([capped]) as stub:
        done = _run_loop(run, stub.url, "--model", "claude-haiku-5-5", "-p", "hi", "--output-format", "json")
    report = json.loads(done.stdout)
    assert len(stub.requests) == 1
    assert report["error"] == ("API Error: 429 rate_limit_error: spend cap (retry-after 3600s; the API kept refusing: "
                               "rate limit, overload or network)")
    bad = (400, {}, {"type": "error", "error": {"type": "invalid_request_error", "message": "messages: bad"}})
    with Stub([bad]) as stub:
        refused = _run_loop(run, stub.url, "--model", "claude-haiku-5-5", "-p", "hi", "--output-format", "json")
    report = json.loads(refused.stdout)
    assert len(stub.requests) == 1 and report["error"] == "API Error: 400 invalid_request_error: messages: bad"
    assert runner.looks_rate_limited(report, refused.stderr, refused.returncode) is False


def test_the_stream_assembler(tmp_path):
    message = _message([THINKING, TOOL], "tool_use", {"input_tokens": 7, "output_tokens": 9})
    assembled = assemble_stream(server_sent_events(sse(message).splitlines(keepends=True)))
    assert assembled.message["content"] == [THINKING, TOOL] and assembled.bad_tool_inputs == frozenset()
    assert assembled.message["stop_reason"] == "tool_use" and assembled.message["usage"]["output_tokens"] == 9
    cut = sse(message).split(b"event: message_stop")[0]
    with pytest.raises(StreamError) as ended:
        assemble_stream(server_sent_events(cut.splitlines(keepends=True)))
    assert ended.value.retryable
    overloaded = b'event: error\ndata: {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}\n\n'
    with pytest.raises(StreamError) as failed:
        assemble_stream(server_sent_events(sse(message).split(b"event: content_block_start")[0].splitlines(keepends=True) + overloaded.splitlines(keepends=True)))
    assert failed.value.retryable and failed.value.message == "API Error: stream overloaded_error: Overloaded"
    broken = sse(message).replace(json.dumps(json.dumps(TOOL["input"])[5:]).encode()[1:-1], b"oops")
    assert assemble_stream(server_sent_events(broken.splitlines(keepends=True))).bad_tool_inputs == frozenset({"toolu_01"})


def test_haiku_prices_and_the_long_prompt_rate_card():
    short = {"input_tokens": 1_000, "output_tokens": 1_000, "cache_read_input_tokens": 90_000, "cache_creation_input_tokens": 9_000}
    assert prices.cost("claude-haiku-5-5", short) == pytest.approx((1_000 * 0.10 + 1_000 * 0.50 + 90_000 * 0.01 + 9_000 * 0.125) / 1e6)
    long = {**short, "cache_read_input_tokens": 190_000}
    assert prices.cost("claude-haiku-5-5", long) == pytest.approx((1_000 * 0.50 + 1_000 * 2.50 + 190_000 * 0.05 + 9_000 * 0.625) / 1e6)
    assert prices.cost("claude-unknown-9", short) is None
    assert prices.window("claude-haiku-5-5") == 1_000_000


def test_the_body_for_models_with_and_without_adaptive_thinking():
    messages = [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]
    old = backends.anthropic_body(Request(model="claude-haiku-4-5", system="s", tools=[], messages=messages, max_tokens=10, effort="low"))
    assert "thinking" not in old and "output_config" not in old
    plain = backends.anthropic_body(Request(model="claude-haiku-5-5", system="s", tools=[], messages=messages, max_tokens=10))
    assert plain["thinking"] == {"type": "adaptive"} and "output_config" not in plain
    assert messages == [{"role": "user", "content": [{"type": "text", "text": "hi"}]}]


def test_the_openai_backend_is_registered_and_refuses_in_this_build(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    done = subprocess.run([str(LOOP), "--backend", "openai", "--model", "m", "-p", "hi"], cwd=run,
                          capture_output=True, text=True, timeout=60, env={**os.environ, "ASSAY_PYTHON": sys.executable})
    assert done.returncode == 2
    assert done.stderr == "ERROR | the openai backend is not implemented in this build; use --backend anthropic or scripted\n"
    missing = _run_loop(run, "http://127.0.0.1:9", "--model", "claude-haiku-5-5", "-p", "hi", key=None)
    assert missing.returncode == 2 and missing.stderr == "ERROR | ANTHROPIC_API_KEY is not set; the anthropic backend needs it\n"
    with pytest.raises(BackendError):
        AnthropicBackend(api_key=KEY, base_url="http://127.0.0.1:9", max_retries=0).complete(
            Request(model="m", system="s", tools=[], messages=[], max_tokens=1))


# Rate-limit headers as the API sends them (mixed case on purpose), and one
# header that is not kept.
LIMITS = {
    "Anthropic-RateLimit-Requests-Limit": "4000", "anthropic-ratelimit-requests-remaining": "3999",
    "anthropic-ratelimit-input-tokens-limit": "2000000", "anthropic-ratelimit-input-tokens-remaining": "1990000",
    "anthropic-ratelimit-output-tokens-limit": "400000", "anthropic-ratelimit-output-tokens-remaining": "399500",
    "anthropic-ratelimit-tokens-reset": "2026-12-08T05:00:00Z", "x-not-a-limit": "1",
}
KEPT = {name.lower(): value for name, value in LIMITS.items() if name.lower().startswith("anthropic-ratelimit-")}
HI = Request(model="claude-haiku-5-5", system="s", tools=[], messages=[{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
             max_tokens=100)


def test_the_rate_limit_headers_of_a_200_are_kept():
    with Stub([(200, LIMITS, SECOND)]) as stub:
        reply = AnthropicBackend(api_key=KEY, base_url=stub.url).complete(HI)
    assert reply.exchange.headers == KEPT
    assert reply.exchange.retried_statuses == [] and reply.exchange.waited_ms == 0 and reply.exchange.retries == 0


def test_a_429_cured_by_a_retry_shows_in_the_exchange():
    slept: list[float] = []
    limited = (429, {"retry-after": "2", "anthropic-ratelimit-input-tokens-remaining": "0"}, RATE_LIMITED[2])
    with Stub([limited, (200, LIMITS, SECOND)]) as stub:
        reply = AnthropicBackend(api_key=KEY, base_url=stub.url, sleep=slept.append, jitter=lambda: 0.5).complete(HI)
    # The headers are the final response's; the 429 is in the retried statuses.
    assert reply.exchange.retried_statuses == [429] and reply.exchange.waited_ms == 2000 and slept == [2.0]
    assert reply.exchange.headers == KEPT and reply.exchange.status == 200


def test_the_headers_of_a_request_that_ends_in_an_error_are_kept():
    refused = (400, {"anthropic-ratelimit-requests-remaining": "12", "retry-after": "1"},
               {"type": "error", "error": {"type": "invalid_request_error", "message": "messages: bad"}})
    with Stub([refused]) as stub, pytest.raises(BackendError) as ended:
        AnthropicBackend(api_key=KEY, base_url=stub.url).complete(HI)
    assert ended.value.exchange.headers == {"anthropic-ratelimit-requests-remaining": "12", "retry-after": "1"}
    assert ended.value.exchange.retried_statuses == [] and ended.value.exchange.waited_ms == 0
    slept: list[float] = []
    limited = (429, {"retry-after": "3", "anthropic-ratelimit-requests-remaining": "0"}, RATE_LIMITED[2])
    with Stub([limited]) as stub, pytest.raises(BackendError) as exhausted:
        AnthropicBackend(api_key=KEY, base_url=stub.url, max_retries=2, sleep=slept.append).complete(HI)
    assert exhausted.value.exchange.headers == {"retry-after": "3", "anthropic-ratelimit-requests-remaining": "0"}
    assert exhausted.value.exchange.retried_statuses == [429, 429] and exhausted.value.exchange.waited_ms == 6000
    # A network error has no status: it is retried under 0, and no headers.
    with pytest.raises(BackendError) as unreachable:
        AnthropicBackend(api_key=KEY, base_url="http://127.0.0.1:9", max_retries=1, sleep=slept.append).complete(HI)
    assert unreachable.value.exchange.retried_statuses == [0] and unreachable.value.exchange.headers == {}


def test_the_request_log_records_the_limits_the_wait_and_the_retried_statuses(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    limited = (429, {"retry-after": "0.05"}, RATE_LIMITED[2])
    with Stub([limited, (200, LIMITS, SECOND)]) as stub:
        done = _run_loop(run, stub.url, "--model", "claude-haiku-5-5", "-p", "hi", "--output-format", "json",
                         "--request-log", str(tmp_path / "r.jsonl"))
    assert done.returncode == 0, done.stderr
    _, entry = [json.loads(line) for line in (tmp_path / "r.jsonl").read_text().splitlines()]
    assert entry["rate_limit"] == KEPT and entry["waited_ms"] == 50 and entry["retried_statuses"] == [429]
    assert entry["retries"] == 1 and entry["status"] == 200
