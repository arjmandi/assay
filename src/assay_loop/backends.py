"""The model backends behind one interface.

The interface, for whoever adds a backend (the OpenAI-compatible one is
next; `openai` is registered below and refuses to start in this build):

- The internal format is the Anthropic Messages API's. `Request.system` is
  the system prompt as text; `Request.tools` the tool definitions as
  `{"name", "description", "input_schema"}` objects; `Request.messages` the
  conversation, a list of `{"role": "user" | "assistant" | "system",
  "content": [block, ...]}` (a `system` message is the harness notice, text
  blocks only, always after a user message and followed by an assistant one
  or last; a backend for an API without mid-conversation system messages
  sends it as a text block in the user message before it) where a block is `text`, `image` (base64 source), `tool_use` (`id`,
  `name`, `input`), `tool_result` (`tool_use_id`, `content` as text or a list
  of text and image blocks, `is_error`), or a `thinking` / `redacted_thinking`
  block the backend itself returned earlier. A backend for another API
  translates these on the way out and its reply on the way back; blocks it
  cannot send (another provider's thinking blocks) it drops from the outgoing
  copy, never from the list, which the loop keeps append-only and never
  edits.
- `Request.tool_choice` is None (the API's default, the model decides) or
  `{"type": "none"}` (no tool call: the compaction request, which keeps the
  tool definitions so the cached prefix stays the same).
- `complete(request)` returns a `Reply`: `content` (blocks in the same
  format), `stop_reason` (`end_turn`, `tool_use`, `max_tokens`, `refusal`,
  `stop_sequence`, `pause_turn`; map the provider's finish reasons onto
  these), `usage` with the four fields `input_tokens`, `output_tokens`,
  `cache_read_input_tokens`, `cache_creation_input_tokens` (zero where the
  provider reports nothing; `input_tokens` is the uncached remainder, so the
  prompt is the sum of the three input fields), `id`, `model`,
  `bad_tool_inputs` (the ids of `tool_use` blocks whose input did not parse:
  the loop answers them with an error result instead of running them) and an
  `Exchange` for the request log (HTTP status, retries, latency, request
  bytes, image parts, request id, the rate-limit headers, the seconds waited
  between attempts and the statuses of the attempts that were retried).
- A failure raises `BackendError`, with `retryable=True` when the request
  failed on rate limits, overload, 5xx or the network and the retries ran
  out. The loop ends the session on it, and a retryable one is reported in
  words the batch runner reads as a usage limit, so the queue pauses.
- Register a factory in `BACKENDS`: it takes the `BackendOptions` the
  command line built and returns the backend.

The `anthropic` backend speaks the Messages API over `urllib`, streaming
(server-sent events), API version 2026-10-21, the key in `x-api-key` from
`ANTHROPIC_API_KEY` and never anywhere else. Its request body
(`anthropic_body`) carries `model`, `max_tokens`, `stream: true`, `system`
as one text block, `tools`, `messages`, and for the models that take them
(`prices.ADAPTIVE`, and any model the table does not know) `thinking:
{"type": "adaptive"}` (with `display` when the command line names one) and
`output_config: {"effort": ...}` when an effort is given; never a sampling
parameter and never `budget_tokens`. Two cache breakpoints of the four the
API allows, both 5-minute: one on the system block, which covers the tools
and the system prompt (the API renders tools first), and one moving with the
conversation, on the last block of the last message (a harness notice's,
when the loop's `--budget-notice` put one last; the API takes a breakpoint
on a mid-conversation system message), so each request reads the whole
prefix the previous one wrote. The breakpoints are placed on a
copy; the conversation itself never carries them. Thinking blocks come back
from the stream exactly as the API sent them (text and signature) and are
passed back unchanged. Retries: 408, 409, 429, 5xx (529 among them), an
error event in the stream and network errors, with exponential backoff and
jitter; `retry-after` is honoured up to `MAX_RETRY_DELAY_SECONDS`, and a
longer one ends the retries at once, so the batch runner's queue pauses
instead. The exchange keeps the response's `anthropic-ratelimit-*` and
`retry-after` headers (names lower-cased; from the final response, or from
the error response when the request ends in an HTTP error), `waited_ms`
(the retry delays slept for this request, summed) and `retried_statuses`
(the status of each attempt that was retried, 0 for a network or stream
error).

The `scripted` backend reads its replies from a JSON file, for tests: a list
(or `{"replies": [...]}`) of objects with `content`, `stop_reason` (default
`tool_use` when the content holds a tool call, else `end_turn`) and `usage`;
an object `{"error": {"status": 429, "message": "...", "retryable": true}}`
raises the error instead. It builds the same body as the `anthropic` backend
to measure the request, so the request log reads the same.
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import random
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, Protocol

from . import prices

API_VERSION = "2026-10-21"
DEFAULT_BASE_URL = "https://api.anthropic.com"
USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
RETRYABLE_STATUS = frozenset({408, 409, 429})
RATE_LIMIT_HEADER_PREFIX = "anthropic-ratelimit-"
# The status recorded for a retried attempt that had no HTTP error status: a
# network error, or a stream that broke or carried an error event.
NO_STATUS = 0
# Error types an `error` event in the stream can carry that a retry can help.
RETRYABLE_STREAM_ERRORS = frozenset({"overloaded_error", "api_error", "rate_limit_error", "timeout_error"})
EPHEMERAL: dict[str, str] = {"type": "ephemeral"}
DEFAULT_MAX_RETRIES = 10
DEFAULT_RETRY_BASE_SECONDS = 1.0
MAX_RETRY_DELAY_SECONDS = 60.0
# The socket's read timeout: the longest silence the stream may hold (the
# API sends `ping` events while a reply is being generated).
REQUEST_TIMEOUT_SECONDS = 600.0


class LoopError(Exception):
    """A usage error, reported as `ERROR | message` with exit status 2."""


@dataclasses.dataclass(frozen=True)
class Request:
    model: str
    system: str
    tools: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    max_tokens: int
    effort: str | None = None
    thinking_display: str | None = None
    tool_choice: dict[str, Any] | None = None
    purpose: str = "turn"


@dataclasses.dataclass
class Exchange:
    status: int | None = None
    retries: int = 0
    latency_ms: int = 0
    request_bytes: int = 0
    image_parts: int = 0
    request_id: str | None = None
    headers: dict[str, str] = dataclasses.field(default_factory=dict)
    waited_ms: int = 0
    retried_statuses: list[int] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class Reply:
    id: str
    model: str
    content: list[dict[str, Any]]
    stop_reason: str
    usage: dict[str, int]
    exchange: Exchange
    stop_details: dict[str, Any] | None = None
    bad_tool_inputs: frozenset[str] = frozenset()


class BackendError(Exception):
    def __init__(self, message: str, *, status: int | str | None, retryable: bool, exchange: Exchange):
        super().__init__(message)
        self.message = message
        self.status = status
        self.retryable = retryable
        self.exchange = exchange


class Backend(Protocol):
    name: str

    def complete(self, request: Request) -> Reply: ...


@dataclasses.dataclass(frozen=True)
class BackendOptions:
    base_url: str | None = None
    script: Path | None = None
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS
    timeout: float = REQUEST_TIMEOUT_SECONDS
    api_key: str | None = dataclasses.field(default=None, repr=False)


def usage_of(raw: Any) -> dict[str, int]:
    """The four token fields of a usage object, zero where absent."""
    source: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {}
    out: dict[str, int] = {}
    for field in USAGE_FIELDS:
        value = source.get(field)
        out[field] = int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0
    return out


def count_images(value: Any) -> int:
    """The image blocks anywhere in a message list (tool results included)."""
    if isinstance(value, list):
        return sum(count_images(item) for item in value)
    if isinstance(value, dict):
        own = 1 if value.get("type") == "image" else 0
        return own + count_images(value.get("content"))
    return 0


def _with_breakpoint(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A copy of the messages with a cache breakpoint on the last block of the
    last message; the originals are not touched."""
    if not messages:
        return []
    out = list(messages[:-1])
    last = dict(messages[-1])
    content = last.get("content")
    blocks: list[Any]
    if isinstance(content, str):
        blocks = [{"type": "text", "text": content}]
    elif isinstance(content, list):
        blocks = list(content)
    else:
        blocks = []
    if blocks and isinstance(blocks[-1], dict):
        blocks[-1] = {**blocks[-1], "cache_control": dict(EPHEMERAL)}
    last["content"] = blocks
    out.append(last)
    return out


def anthropic_body(request: Request) -> dict[str, Any]:
    """The Messages API request body for one request."""
    body: dict[str, Any] = {
        "model": request.model,
        "max_tokens": request.max_tokens,
        "stream": True,
        "system": [{"type": "text", "text": request.system, "cache_control": dict(EPHEMERAL)}],
        "tools": [dict(tool) for tool in request.tools],
        "messages": _with_breakpoint(request.messages),
    }
    if request.model in prices.ADAPTIVE or not prices.known(request.model):
        thinking: dict[str, Any] = {"type": "adaptive"}
        if request.thinking_display:
            thinking["display"] = request.thinking_display
        body["thinking"] = thinking
        if request.effort:
            body["output_config"] = {"effort": request.effort}
    if request.tool_choice is not None:
        body["tool_choice"] = dict(request.tool_choice)
    return body


def _api_error_text(status: int, raw: bytes) -> str:
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        error = payload["error"]
        return f"API Error: {status} {error.get('type', 'error')}: {error.get('message', '')}".rstrip(": ")
    text = raw.decode("utf-8", errors="replace").strip()[:300]
    return f"API Error: {status} {text}".rstrip()


def _retry_after(headers: Any) -> float | None:
    if headers is None:
        return None
    value = headers.get("retry-after")
    if value is None:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return None


def rate_limit_headers(headers: Any) -> dict[str, str]:
    """The `anthropic-ratelimit-*` and `retry-after` headers, names lower-cased."""
    if headers is None:
        return {}
    out: dict[str, str] = {}
    for name, value in headers.items():
        lowered = str(name).lower()
        if lowered.startswith(RATE_LIMIT_HEADER_PREFIX) or lowered == "retry-after":
            out[lowered] = str(value)
    return out


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class StreamError(Exception):
    """An `error` event in the stream, or a stream that ended early."""

    def __init__(self, message: str, *, retryable: bool):
        super().__init__(message)
        self.message = message
        self.retryable = retryable


def server_sent_events(lines: Iterable[bytes]) -> Iterable[tuple[str | None, str]]:
    """The (event, data) pairs of a server-sent event stream."""
    event: str | None = None
    data: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            if data:
                yield event, "\n".join(data)
            event, data = None, []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value[1:] if value.startswith(" ") else value
        if field == "event":
            event = value
        elif field == "data":
            data.append(value)
    if data:
        yield event, "\n".join(data)


@dataclasses.dataclass
class Assembled:
    message: dict[str, Any]
    bad_tool_inputs: frozenset[str]


def assemble_stream(events: Iterable[tuple[str | None, str]]) -> Assembled:
    """The message a Messages API stream describes, its content blocks built
    from their deltas exactly as sent (thinking text and signature included)."""
    message: dict[str, Any] | None = None
    blocks: dict[int, dict[str, Any]] = {}
    partial: dict[int, list[str]] = {}
    bad: set[str] = set()
    stopped = False
    for _event, data in events:
        try:
            payload = json.loads(data)
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        kind = payload.get("type")
        if kind == "message_start" and isinstance(payload.get("message"), dict):
            message = dict(payload["message"])
            message["content"] = []
            message["usage"] = dict(message.get("usage") or {})
        elif kind == "content_block_start" and isinstance(payload.get("content_block"), dict):
            index = int(payload.get("index", len(blocks)))
            block = dict(payload["content_block"])
            if block.get("type") == "tool_use":
                partial[index] = []
            blocks[index] = block
        elif kind == "content_block_delta" and isinstance(payload.get("delta"), dict):
            index = int(payload.get("index", 0))
            growing = blocks.setdefault(index, {})
            piece = _mapping(payload["delta"])
            dtype = piece.get("type")
            if dtype == "text_delta":
                growing["text"] = str(growing.get("text") or "") + str(piece.get("text") or "")
            elif dtype == "thinking_delta":
                growing["thinking"] = str(growing.get("thinking") or "") + str(piece.get("thinking") or "")
            elif dtype == "signature_delta":
                growing["signature"] = str(growing.get("signature") or "") + str(piece.get("signature") or "")
            elif dtype == "input_json_delta":
                partial.setdefault(index, []).append(str(piece.get("partial_json") or ""))
            elif dtype == "citations_delta" and "citation" in piece:
                growing.setdefault("citations", []).append(piece["citation"])
        elif kind == "content_block_stop":
            index = int(payload.get("index", 0))
            finished = blocks.get(index)
            if finished is not None and finished.get("type") == "tool_use" and index in partial:
                text = "".join(partial.pop(index))
                try:
                    parsed = json.loads(text) if text.strip() else {}
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict):
                    finished["input"] = parsed
                else:
                    finished["input"] = {}
                    bad.add(str(finished.get("id") or ""))
        elif kind == "message_delta" and message is not None:
            change = _mapping(payload.get("delta"))
            for key in ("stop_reason", "stop_sequence", "stop_details"):
                if key in change:
                    message[key] = change[key]
            usage = payload.get("usage")
            if isinstance(usage, dict):
                message["usage"].update({key: value for key, value in usage.items() if value is not None})
        elif kind == "message_stop":
            stopped = True
        elif kind == "error":
            error = _mapping(payload.get("error"))
            etype = str(error.get("type") or "error")
            raise StreamError(
                f"API Error: stream {etype}: {error.get('message', '')}".rstrip(": "),
                retryable=etype in RETRYABLE_STREAM_ERRORS,
            )
    if message is None or not stopped:
        raise StreamError("API Error: network: the stream ended before the message was complete", retryable=True)
    # A tool_use block that never saw its stop event has no input to trust.
    for index in partial:
        unfinished = blocks.get(index)
        if unfinished is not None:
            unfinished["input"] = {}
            bad.add(str(unfinished.get("id") or ""))
    message["content"] = [blocks[index] for index in sorted(blocks)]
    return Assembled(message=message, bad_tool_inputs=frozenset(bad))


class AnthropicBackend:
    name = "anthropic"

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
    ):
        self._api_key = api_key
        self.url = base_url.rstrip("/") + "/v1/messages"
        self.max_retries = max_retries
        self.retry_base_seconds = retry_base_seconds
        self.timeout = timeout
        self.sleep = sleep
        self.jitter = jitter

    def __repr__(self) -> str:
        return f"AnthropicBackend(url={self.url!r})"

    def delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return retry_after
        ceiling = min(MAX_RETRY_DELAY_SECONDS, self.retry_base_seconds * (2.0 ** attempt))
        return ceiling * (0.5 + 0.5 * self.jitter())

    def complete(self, request: Request) -> Reply:
        body = anthropic_body(request)
        data = json.dumps(body).encode("utf-8")
        exchange = Exchange(request_bytes=len(data), image_parts=count_images(body["messages"]))
        headers = {
            "content-type": "application/json",
            "accept": "text/event-stream",
            "anthropic-version": API_VERSION,
            "x-api-key": self._api_key,
        }
        started = time.monotonic()
        attempt = 0
        while True:
            status: int | None = None
            retry_after: float | None = None
            # The status this attempt is recorded under if it is retried.
            attempt_status = NO_STATUS
            exchange.headers = {}
            try:
                http_request = urllib.request.Request(self.url, data=data, headers=headers, method="POST")
                with urllib.request.urlopen(http_request, timeout=self.timeout) as response:
                    status = int(response.status)
                    exchange.status = status
                    exchange.request_id = response.headers.get("request-id")
                    exchange.headers = rate_limit_headers(response.headers)
                    assembled = assemble_stream(server_sent_events(response))
                exchange.latency_ms = int((time.monotonic() - started) * 1000)
                return self._reply(assembled, request, exchange)
            except urllib.error.HTTPError as error:
                status = int(error.code)
                attempt_status = status
                raw_error = error.read() if error.fp is not None else b""
                message = _api_error_text(status, raw_error)
                retry_after = _retry_after(error.headers)
                retryable = status in RETRYABLE_STATUS or status >= 500
                exchange.request_id = error.headers.get("request-id") if error.headers is not None else None
                exchange.headers = rate_limit_headers(error.headers)
            except StreamError as error:
                message = error.message
                retryable = error.retryable
            except (urllib.error.URLError, http.client.HTTPException, TimeoutError, ConnectionError, OSError) as error:
                reason = getattr(error, "reason", None) or error
                message = f"API Error: network: {reason}"
                retryable = True
            exchange.status = status
            exchange.latency_ms = int((time.monotonic() - started) * 1000)
            too_long = retry_after is not None and retry_after > MAX_RETRY_DELAY_SECONDS
            if not retryable or attempt >= self.max_retries or too_long:
                if retryable:
                    why = f"retry-after {retry_after:g}s" if too_long else f"after {attempt} retries"
                    message = f"{message} ({why}; the API kept refusing: rate limit, overload or network)"
                raise BackendError(
                    message, status=status if status is not None else "network", retryable=retryable, exchange=exchange,
                )
            wait = self.delay(attempt, retry_after)
            exchange.retried_statuses.append(attempt_status)
            exchange.waited_ms += int(round(wait * 1000))
            self.sleep(wait)
            attempt += 1
            exchange.retries = attempt

    def _reply(self, assembled: Assembled, request: Request, exchange: Exchange) -> Reply:
        payload = assembled.message
        details = payload.get("stop_details")
        return Reply(
            id=str(payload.get("id") or ""),
            model=str(payload.get("model") or request.model),
            content=[block for block in payload["content"] if isinstance(block, dict)],
            stop_reason=str(payload.get("stop_reason") or "end_turn"),
            usage=usage_of(payload.get("usage")),
            exchange=exchange,
            stop_details=details if isinstance(details, dict) else None,
            bad_tool_inputs=assembled.bad_tool_inputs,
        )


class ScriptedBackend:
    name = "scripted"

    def __init__(self, script: Path):
        try:
            loaded = json.loads(Path(script).read_text())
        except (OSError, ValueError) as error:
            raise LoopError(f"the script {script} cannot be read: {error}") from None
        entries = loaded.get("replies") if isinstance(loaded, dict) else loaded
        if not isinstance(entries, list) or not all(isinstance(entry, dict) for entry in entries):
            raise LoopError(f"the script {script} holds no list of reply objects")
        self.entries: list[dict[str, Any]] = list(entries)
        self.served = 0
        self.requests: list[Request] = []

    def complete(self, request: Request) -> Reply:
        # A snapshot: the session keeps appending to the list it passed.
        self.requests.append(dataclasses.replace(request, messages=json.loads(json.dumps(request.messages))))
        body = anthropic_body(request)
        exchange = Exchange(
            status=200, request_bytes=len(json.dumps(body).encode("utf-8")), image_parts=count_images(body["messages"]),
        )
        if not self.entries:
            exchange.status = None
            raise BackendError("the script has no reply left", status=None, retryable=False, exchange=exchange)
        entry = self.entries.pop(0)
        self.served += 1
        error = entry.get("error")
        if isinstance(error, dict):
            status = error.get("status")
            exchange.status = status if isinstance(status, int) else None
            exchange.retries = int(error.get("retries", 0) or 0)
            raise BackendError(
                str(error.get("message") or "scripted error"),
                status=status if isinstance(status, (int, str)) else None,
                retryable=bool(error.get("retryable", True)),
                exchange=exchange,
            )
        content = entry.get("content")
        blocks = [dict(block) for block in content if isinstance(block, dict)] if isinstance(content, list) else []
        has_tool = any(block.get("type") == "tool_use" for block in blocks)
        details = entry.get("stop_details")
        return Reply(
            id=str(entry.get("id") or f"msg_scripted_{self.served}"),
            model=request.model,
            content=blocks,
            stop_reason=str(entry.get("stop_reason") or ("tool_use" if has_tool else "end_turn")),
            usage=usage_of(entry.get("usage")),
            exchange=exchange,
            stop_details=details if isinstance(details, dict) else None,
        )


def _anthropic(options: BackendOptions) -> Backend:
    if not options.api_key:
        raise LoopError("ANTHROPIC_API_KEY is not set; the anthropic backend needs it")
    return AnthropicBackend(
        api_key=options.api_key,
        base_url=options.base_url or DEFAULT_BASE_URL,
        max_retries=options.max_retries,
        retry_base_seconds=options.retry_base_seconds,
        timeout=options.timeout,
    )


def _scripted(options: BackendOptions) -> Backend:
    if options.script is None:
        raise LoopError("the scripted backend needs --script FILE")
    return ScriptedBackend(options.script)


def _openai(options: BackendOptions) -> Backend:
    raise LoopError("the openai backend is not implemented in this build; use --backend anthropic or scripted")


BACKENDS: dict[str, Callable[[BackendOptions], Backend]] = {
    "anthropic": _anthropic,
    "openai": _openai,
    "scripted": _scripted,
}


def make_backend(name: str, options: BackendOptions) -> Backend:
    factory = BACKENDS.get(name)
    if factory is None:
        raise LoopError(f"--backend {name} is not one of {', '.join(sorted(BACKENDS))}")
    return factory(options)
