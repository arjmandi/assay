"""One session: the message list, the turns, compaction, the budget, the
Stop hooks and the report.

The message list is append-only. It starts with the rendered prompt as the
first user message; each turn appends the model's reply as it came back and,
when the reply called tools, one user message with every result in the
order of the calls. The only blocks left out of an appended reply are the
ones the API would refuse on the next request (an empty text block, a
thinking block without its signature, which only a reply cut by the output
limit can hold); nothing already sent is ever edited.

With `--budget-notice`, a harness notice goes into the list before each
turn that follows a user message (the first prompt, tool results, a cut
reply's note, Stop hook feedback, the message a compaction carries): one
line, labelled as the harness's and not the user's, with the dollars spent,
the cap and what is left (when `--max-budget-usd` is set and the model has a
price), the context in use against the context limit, and the fact that
earlier turns are condensed automatically when the context fills and the
session goes on. It is a `role: "system"` message inside `messages` (the
Messages API takes these on Haiku 5.5 without a beta header, after a user
message and followed by an assistant turn or last), written once and sent
byte for byte the same in every later request. The transcript records it as
a `system` line with `subtype: "harness_notice"`. The one exception to
append-only: a reply with nothing sendable leaves no assistant turn after
the notice, and a notice may not be followed by a user message, so that
notice is taken out again.

With `--persistence-note`, the system prompt gains `PERSISTENCE_NOTE`, a
paragraph on keeping at the work over a long session, which names no world
and no tool of the harness.

A turn is one request and its reply (`num_turns` counts them, `--max-turns`
caps them, the compaction request is not one). After each reply:

- `refusal`: the session ends with an error report.
- `max_tokens`: the reply was cut. Its tool calls are not run (their input
  may be incomplete); each gets an error result, and a user note asks the
  model to go on in smaller pieces.
- tool calls: each runs in turn (a PreToolUse hook may refuse it), and the
  results go back in one user message.
- no tool call: the Stop hooks run (`hooks.py`). A block appends the
  feedback as a user message and the session goes on; otherwise it ends,
  and the reply's text is the report's `result`. After eight consecutive
  blocks with no tool call between them the next block is overridden, as
  Claude Code does.

Before each request: the budget (`--max-budget-usd`, from the list prices in
`prices.py`; checked against the spend so far, so the last request may pass
it by one request's cost), the turn cap, and compaction. When the previous
request's prompt (its three input token fields together) reached the
threshold, 80% of `--context-limit` (default the model's context window),
the same model is asked, with the same system prompt and tools and no tool
call allowed, for a handoff record of the observable work under five fixed
headings (`COMPACT_HEADINGS`), which the request says is not a record of
private reasoning. A record is rejected when it is empty, opens by
declining, is shorter than `COMPACT_MIN_CHARS` characters or lacks a
heading, or when the reply's stop reason is `refusal`; a rejected record is
asked for once more, with the reason and `COMPACT_RETRY` added to the
request. The list then starts again from the original prompt and one user
message: the accepted record between a preamble and a closing line that
tells the model to resume, or, when both attempts were rejected, the
fallback note (`COMPACT_FALLBACK`), which says the earlier part could not be
summarised, names the transcript, and tells the model to re-read its own
notes and state before acting. No refused record is ever carried, and no
thinking block crosses a compaction. The transcript records a compaction
line; the request log's compaction lines carry `attempt`, `rejected` (the
reason, or null), `outcome` (`summary`, `retry` or `fallback`) and the
session's running counts `compactions`, `summaries_rejected` and
`compaction_fallbacks`, which the report carries too.

The report on stdout is one JSON object in the shape of `claude -p
--output-format json`: `type: "result"`, `subtype` (`success`,
`error_max_turns`, `error_max_budget_usd`, `error_during_execution`),
`is_error`, `result` (the final reply's text on success, empty on an error,
so the model's own words never reach the runner's usage-limit check),
`num_turns`, `session_id`, `total_cost_usd` (null for a model without a
price), `duration_ms`, `duration_api_ms`, `usage` (the four token fields,
summed), `modelUsage`, `stop_reason`, `permission_denials`, the compaction
counts (`compactions`, `summaries_rejected`, `compaction_fallbacks`), the
two flags (`budget_notice`, `persistence_note`), and on an error
`errors` and `error` (the message) and `api_error_status`. A backend error
whose retries ran out says so in words the batch runner reads as a usage
limit (`looks_rate_limited`), so its queue pauses.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import re
import signal
import sys
import time
import uuid
from pathlib import Path
from types import FrameType
from typing import Any

from . import prices
from .backends import Backend, BackendError, Reply, Request, USAGE_FIELDS
from .hooks import Hooks, stop_block_cap, stop_feedback
from .tools import TOOL_DEFINITIONS, Workspace
from .transcript import JsonLines, Transcript, now

DEFAULT_MAX_TOKENS = 64_000
COMPACT_RATIO = 0.8
CUT_NOTE = (
    "Your previous reply was cut off by the output token limit. Continue from where it stopped, "
    "and break the remaining work into smaller pieces."
)
CUT_TOOL_NOTE = "The reply was cut off by the output token limit before this call was complete, so it was not run."
BAD_INPUT_NOTE = "The tool input was not valid JSON, so the call was not run."
COMPACT_HEADINGS = ("Task and constraints", "Work done", "Current state", "Files written", "Next step")
COMPACT_MIN_CHARS = 1500
COMPACT_REQUEST = (
    "The context is nearly full, so the conversation so far is about to be replaced by a handoff record "
    "that you write now; the session then goes on from the first message and this record alone. The "
    "record covers observable work only: what the task asks, what was run and what came back, and where "
    "things stand. It is not a record of your private reasoning and should hold none of it; everything it "
    "needs is in the messages and tool results above. Write it under these five headings, in this order, "
    "each on a line of its own:\n\n"
    + "\n".join(f"## {heading}" for heading in COMPACT_HEADINGS)
    + "\n\nUnder Task and constraints, restate the task and its rules as the first message gives them. "
    "Under Work done, list the steps in order, each with the command or tool call and what it returned, "
    "keeping the values and errors that matter. Under Current state, say where the work stands and what "
    "has been established. Under Files written, give each file's path and what it holds. Under Next step, "
    "say what you were about to do. Reply with the record alone, and call no tool."
)
COMPACT_RETRY = (
    "The previous attempt at this record could not be used: {reason}. Write it again. It records actions "
    "and their visible results, all of which are in the messages above, so it needs no private reasoning "
    "and there is nothing in it to decline. Use all five headings, and give enough detail to resume from "
    "the record alone."
)
COMPACT_PREAMBLE = (
    "This session continues from an earlier part that ran out of context. The handoff record below was "
    "written at that point and covers the work so far."
)
COMPACT_RESUME = (
    "Pick up the work at the next step now: do not recap the record and do not ask whether to go on."
)
COMPACT_FALLBACK = (
    "This session continues from an earlier part that ran out of context, and that part could not be "
    "summarised. Its transcript is kept at {transcript}, a record for the operator; the task's own rules on "
    "what you may read still apply. Before you act, re-read your own notes and files and check the current "
    "state of the work, then go on with the task from there without asking whether to continue."
)
DECLINE = re.compile(
    r"(i['’]?m sorry|sorry|i apologi[sz]e|i can(not|['’]?t)|i won['’]?t|i will not|"
    r"i['’]?m (not able|unable)|i am (not able|unable)|unfortunately|i must decline|i need to decline|"
    r"i['’]?m not going to|i (do not|don['’]?t) (think|feel))\b",
    re.IGNORECASE,
)
NOTICE_LABEL = "Harness notice (from the session's harness, not from the user):"
PERSISTENCE_NOTE = (
    "On working through a long session. A long conversation is no reason to wrap up or to hand the work "
    "on: the context is managed for you, and earlier turns are condensed when it fills. The session lasts "
    "as long as the work goes on, and the size of the task is no reason to stop early. End when the task "
    "is done, or when nothing is left that you can still do. Before you report that a step will fail, try "
    "it and see what happens. When one part is stuck, finish the parts that do not depend on it. Once you "
    "have enough information to act, act instead of gathering more. Keep your working state in files (what "
    "you found, what you tried, the next step), because long reasoning can be lost when earlier turns are "
    "condensed."
)


def system_prompt(cwd: Path, shell: str, *, persistence_note: bool = False) -> str:
    """The system prompt: the session's mechanics and nothing of the task,
    which the first user message carries; with `persistence_note`, the
    paragraph on persistence after the mechanics."""
    today = dt.date.today().isoformat()
    note = f"{PERSISTENCE_NOTE}\n\n" if persistence_note else ""
    return (
        "You are an agent running a headless session: there is no user to answer questions while it runs. "
        "You work through six tools: Bash, Read, Glob, Grep, Write and Edit. Your working directory is "
        f"{cwd}; Bash starts there, and Write and Edit may change files only inside it. Give file tools "
        "absolute paths. The session ends when you reply without calling a tool.\n\n"
        f"{note}Environment: platform {sys.platform}, shell {Path(shell).name}, date {today}."
    )


def budget_notice(*, spent: float | None, cap: float | None, context: int | None, window: int) -> str:
    """The notice's text: the dollars when there are a cap and a price, the
    context in use (None before the first reply and right after a
    compaction, when no figure is known), and what happens when it fills."""
    parts = [NOTICE_LABEL]
    if spent is not None and cap is not None:
        parts.append(f"${spent:.2f} spent of the ${cap:.2f} budget, ${max(cap - spent, 0.0):.2f} left.")
    if context is None:
        parts.append(f"Context limit {window:,} tokens.")
    else:
        parts.append(f"Context in use: about {context:,} of {window:,} tokens.")
    parts.append("When the context fills, earlier turns are condensed automatically and the session goes on.")
    return " ".join(parts)


def summary_problem(summary: str, stop_reason: str | None) -> str | None:
    """Why a handoff record cannot be carried, or None when it can."""
    if stop_reason == "refusal":
        return "the reply was declined (stop reason refusal)"
    if not summary:
        return "it was empty"
    if DECLINE.match(summary.lstrip("#*_> \t\n")):
        return "it opened by declining instead of giving the record"
    if len(summary) < COMPACT_MIN_CHARS:
        return f"it was {len(summary):,} characters long, too short to resume from"
    missing = [
        heading for heading in COMPACT_HEADINGS
        if not re.search(rf"^[#*_\s]*{re.escape(heading)}", summary, re.IGNORECASE | re.MULTILINE)
    ]
    if missing:
        return "it lacked the heading(s) " + ", ".join(missing)
    return None


@dataclasses.dataclass
class Options:
    model: str
    prompt: str
    cwd: Path
    effort: str | None = None
    thinking_display: str | None = None
    max_budget_usd: float | None = None
    max_turns: int | None = None
    max_tokens: int = DEFAULT_MAX_TOKENS
    context_limit: int | None = None
    transcript: Path | None = None
    request_log: Path | None = None
    budget_notice: bool = False
    persistence_note: bool = False
    session_id: str = dataclasses.field(default_factory=lambda: str(uuid.uuid4()))


class Terminated(Exception):
    def __init__(self, signum: int):
        super().__init__(f"terminated by signal {signum}")
        self.signum = signum


def text_of(content: list[dict[str, Any]]) -> str:
    return "\n".join(str(block.get("text") or "") for block in content if block.get("type") == "text").strip()


def sendable(content: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The reply's blocks the API takes back: all but empty text blocks and
    thinking blocks without a signature."""
    out = []
    for block in content:
        kind = block.get("type")
        if kind == "text" and not str(block.get("text") or ""):
            continue
        if kind == "thinking" and not block.get("signature"):
            continue
        out.append(block)
    return out


class Session:
    def __init__(self, options: Options, backend: Backend):
        self.options = options
        self.backend = backend
        self.workspace = Workspace(options.cwd)
        self.system = system_prompt(self.workspace.root, self.workspace.shell, persistence_note=options.persistence_note)
        self.tools = [dict(tool) for tool in TOOL_DEFINITIONS]
        self.transcript = Transcript(options.transcript, session_id=options.session_id, cwd=self.workspace.root)
        self.request_log = JsonLines(options.request_log)
        self.hooks = Hooks(
            self.workspace.root, session_id=options.session_id,
            transcript_path=str(options.transcript) if options.transcript else "",
        )
        self.priced = prices.known(options.model)
        self.window = options.context_limit or prices.window(options.model)
        self.threshold = int(self.window * COMPACT_RATIO)
        self.first: dict[str, Any] = {"role": "user", "content": [{"type": "text", "text": options.prompt}]}
        self.messages: list[dict[str, Any]] = []
        self.usage = {field: 0 for field in USAGE_FIELDS}
        self.cost = 0.0
        self.turns = 0
        self.api_ms = 0
        self.last_prompt_tokens = 0
        self.stop_reason: str | None = None
        self.compactions = 0
        self.summaries_rejected = 0
        self.compaction_fallbacks = 0
        self.started = time.monotonic()

    # ---- the pieces ------------------------------------------------------------
    def append_user(self, content: list[dict[str, Any]], **extra: Any) -> None:
        message = {"role": "user", "content": content}
        self.messages.append(message)
        self.transcript.user(content, **extra)

    def request(self, messages: list[dict[str, Any]], *, purpose: str) -> Reply:
        reply, cost = self.call(messages, purpose=purpose)
        self.log_request(purpose, reply, reply.exchange, cost=cost)
        return reply

    def call(self, messages: list[dict[str, Any]], *, purpose: str) -> tuple[Reply, float | None]:
        """One request, its usage and cost counted; a failed one is logged
        here, a successful one by the caller, which may add fields."""
        request = Request(
            model=self.options.model, system=self.system, tools=self.tools, messages=messages,
            max_tokens=self.options.max_tokens, effort=self.options.effort,
            thinking_display=self.options.thinking_display,
            tool_choice={"type": "none"} if purpose == "compaction" else None, purpose=purpose,
        )
        try:
            reply = self.backend.complete(request)
        except BackendError as error:
            self.api_ms += error.exchange.latency_ms
            self.log_request(purpose, None, error.exchange, error=error.message)
            raise
        self.api_ms += reply.exchange.latency_ms
        cost = prices.cost(self.options.model, reply.usage)
        for field in USAGE_FIELDS:
            self.usage[field] += reply.usage[field]
        if cost is not None:
            self.cost += cost
        return reply, cost

    def log_request(self, purpose: str, reply: Reply | None, exchange: Any, *, cost: float | None = None,
                    error: str | None = None, extra: dict[str, Any] | None = None) -> None:
        usage = reply.usage if reply is not None else {field: 0 for field in USAGE_FIELDS}
        record: dict[str, Any] = {
            "time": now(), "purpose": purpose, "latency_ms": exchange.latency_ms, "status": exchange.status,
            "retries": exchange.retries, **usage, "prompt_tokens": prices.prompt_tokens(usage),
            "stop_reason": reply.stop_reason if reply is not None else None,
            "tool_calls": sum(1 for block in reply.content if block.get("type") == "tool_use") if reply else 0,
            "image_parts": exchange.image_parts, "request_bytes": exchange.request_bytes,
            "cost_usd": round(cost, 8) if cost is not None else None, "request_id": exchange.request_id,
            "rate_limit": dict(exchange.headers), "waited_ms": exchange.waited_ms,
            "retried_statuses": list(exchange.retried_statuses),
        }
        if error is not None:
            record["error"] = error
        if extra:
            record.update(extra)
        self.request_log.write(record)

    def compact(self) -> None:
        """Replace the list by the prompt and one carried message: the
        handoff record when one of the two attempts gave a usable one, the
        fallback note otherwise. A failed request raises BackendError."""
        pre = self.last_prompt_tokens
        ask = COMPACT_REQUEST
        record: str | None = None
        attempts = 0
        for attempt in (1, 2):
            attempts = attempt
            messages = [*self.messages, {"role": "user", "content": [{"type": "text", "text": ask}]}]
            reply, cost = self.call(messages, purpose="compaction")
            candidate = text_of(reply.content)
            problem = summary_problem(candidate, reply.stop_reason)
            if problem is None:
                record = candidate
                outcome = "summary"
                self.compactions += 1
            else:
                self.summaries_rejected += 1
                outcome = "retry" if attempt == 1 else "fallback"
                if attempt == 2:
                    self.compactions += 1
                    self.compaction_fallbacks += 1
            self.log_request("compaction", reply, reply.exchange, cost=cost, extra={
                "attempt": attempt, "rejected": problem, "outcome": outcome, "compactions": self.compactions,
                "summaries_rejected": self.summaries_rejected, "compaction_fallbacks": self.compaction_fallbacks,
            })
            if problem is None:
                break
            ask = f"{COMPACT_REQUEST}\n\n{COMPACT_RETRY.format(reason=problem)}"
        if record is not None:
            text = f"{COMPACT_PREAMBLE}\n\n{record}\n\n{COMPACT_RESUME}"
        else:
            where = str(self.options.transcript) if self.options.transcript else "(no transcript was kept)"
            text = COMPACT_FALLBACK.format(transcript=where)
        # The new list holds the first prompt and this message alone: no
        # thinking block and no rejected record crosses the boundary.
        carried = {"role": "user", "content": [{"type": "text", "text": text}]}
        self.transcript.compaction(pre, carried["content"], attempts=attempts, fallback=record is None)
        self.messages = [self.first, carried]
        self.last_prompt_tokens = 0

    def add_notice(self) -> None:
        """With --budget-notice, the harness notice after a user message,
        appended once and never changed."""
        if not self.options.budget_notice or self.messages[-1]["role"] != "user":
            return
        spent = self.cost if self.priced and self.options.max_budget_usd is not None else None
        text = budget_notice(
            spent=spent, cap=self.options.max_budget_usd, context=self.last_prompt_tokens or None, window=self.window,
        )
        content = [{"type": "text", "text": text}]
        self.messages.append({"role": "system", "content": content})
        self.transcript.notice(content)

    def run_tools(self, reply: Reply, *, cut: bool) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for block in reply.content:
            if block.get("type") != "tool_use":
                continue
            ident = str(block.get("id") or "")
            name = str(block.get("name") or "")
            tool_input = block.get("input")
            if cut:
                results.append({"type": "tool_result", "tool_use_id": ident, "content": CUT_TOOL_NOTE, "is_error": True})
                continue
            if ident in reply.bad_tool_inputs:
                results.append({"type": "tool_result", "tool_use_id": ident, "content": BAD_INPUT_NOTE, "is_error": True})
                continue
            denied = self.hooks.pre_tool_use(name, tool_input, ident)
            if denied is not None:
                results.append({"type": "tool_result", "tool_use_id": ident, "content": denied, "is_error": True})
                continue
            outcome = self.workspace.run(name, tool_input)
            result: dict[str, Any] = {"type": "tool_result", "tool_use_id": ident, "content": outcome.content}
            if outcome.is_error:
                result["is_error"] = True
            results.append(result)
            self.hooks.post_tool_use(name, tool_input, ident, outcome.content)
        return results

    # ---- the session -------------------------------------------------------------
    def run(self) -> tuple[dict[str, Any], int]:
        """Play the session to its end; the report and the exit status."""
        previous = {
            signum: signal.signal(signum, self._on_signal) for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        }
        try:
            return self._play()
        except Terminated as stop:
            self.workspace.kill_active()
            return self.report("error_during_execution", error=str(stop)), 128 + stop.signum
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
            self.transcript.close()
            self.request_log.close()

    def _on_signal(self, signum: int, _frame: FrameType | None) -> None:
        self.workspace.kill_active()
        raise Terminated(signum)

    def _play(self) -> tuple[dict[str, Any], int]:
        # The log's header: the limit this session compacts at.
        self.request_log.write({
            "time": now(), "purpose": "session", "session_id": self.options.session_id, "model": self.options.model,
            "context_limit": self.window,
            "compact_threshold": self.threshold, "budget_notice": self.options.budget_notice,
            "persistence_note": self.options.persistence_note,
        })
        self.messages = [self.first]
        self.transcript.user(self.first["content"])
        stop_hook_active = False
        consecutive_blocks = 0
        cap = stop_block_cap()
        while True:
            budget = self.options.max_budget_usd
            if budget is not None and self.priced and self.cost >= budget:
                return self.report(
                    "error_max_budget_usd",
                    error=f"the session stopped at its budget: ${self.cost:.4f} spent of ${budget:g} (--max-budget-usd)",
                ), 1
            if self.options.max_turns is not None and self.turns >= self.options.max_turns:
                return self.report("error_max_turns", error=f"the session reached --max-turns {self.options.max_turns}"), 1
            if self.last_prompt_tokens >= self.threshold and len(self.messages) > 1:
                try:
                    self.compact()
                except BackendError as error:
                    return self.backend_failure(error)
            self.add_notice()
            try:
                reply = self.request(self.messages, purpose="turn")
            except BackendError as error:
                return self.backend_failure(error)
            self.turns += 1
            self.stop_reason = reply.stop_reason
            self.last_prompt_tokens = prices.prompt_tokens(reply.usage)
            content = sendable(reply.content)
            message = {
                "id": reply.id, "type": "message", "role": "assistant", "model": reply.model, "content": content,
                "stop_reason": reply.stop_reason, "stop_sequence": None, "usage": reply.usage,
            }
            self.transcript.assistant(message, request_id=reply.exchange.request_id)
            if content:
                self.messages.append({"role": "assistant", "content": content})
            elif self.messages[-1]["role"] == "system":
                # Nothing to send back, so no assistant turn would follow the
                # notice; the next message is a user one, which may not.
                self.messages.pop()
            if reply.stop_reason == "refusal":
                category = (reply.stop_details or {}).get("category")
                return self.report(
                    "error_during_execution",
                    error=f"the model declined the request (stop reason refusal, category {category})",
                ), 1
            called = any(block.get("type") == "tool_use" for block in content)
            if reply.stop_reason == "max_tokens":
                results = self.run_tools(reply, cut=True) if called else []
                self.append_user([*results, {"type": "text", "text": CUT_NOTE}])
                continue
            if called:
                consecutive_blocks = 0
                self.append_user(self.run_tools(reply, cut=False))
                continue
            final = text_of(content)
            outcomes = self.hooks.stop(stop_hook_active=stop_hook_active, last_assistant_message=final)
            if any(outcome.blocked for outcome in outcomes) and consecutive_blocks < cap:
                consecutive_blocks += 1
                stop_hook_active = True
                self.append_user([{"type": "text", "text": stop_feedback(outcomes)}], isMeta=True)
                continue
            return self.report("success", result=final), 0

    def backend_failure(self, error: BackendError) -> tuple[dict[str, Any], int]:
        return self.report("error_during_execution", error=error.message, status=error.status), 1

    def report(self, subtype: str, *, result: str = "", error: str | None = None,
               status: int | str | None = None) -> dict[str, Any]:
        cost = round(self.cost, 8) if self.priced else None
        report: dict[str, Any] = {
            "type": "result",
            "subtype": subtype,
            "is_error": subtype != "success",
            "duration_ms": int((time.monotonic() - self.started) * 1000),
            "duration_api_ms": self.api_ms,
            "num_turns": self.turns,
            "result": result if subtype == "success" else "",
            "stop_reason": self.stop_reason,
            "session_id": self.options.session_id,
            "total_cost_usd": cost,
            "usage": dict(self.usage),
            "modelUsage": {
                self.options.model: {
                    "inputTokens": self.usage["input_tokens"],
                    "outputTokens": self.usage["output_tokens"],
                    "cacheReadInputTokens": self.usage["cache_read_input_tokens"],
                    "cacheCreationInputTokens": self.usage["cache_creation_input_tokens"],
                    "costUSD": cost,
                    "contextWindow": self.window,
                },
            },
            "permission_denials": [],
            "compactions": self.compactions,
            "summaries_rejected": self.summaries_rejected,
            "compaction_fallbacks": self.compaction_fallbacks,
            "budget_notice": self.options.budget_notice,
            "persistence_note": self.options.persistence_note,
        }
        if error is not None:
            report["errors"] = [error]
            report["error"] = error
            report["api_error_status"] = status
        return report
