"""The session's two logs, both JSONL and both kept outside the run directory.

The transcript (`--transcript`) is in Claude Code's line shape: one object
per message, `type` (`user` or `assistant`), `message` (the API message; an
assistant line's carries `id`, `type: "message"`, `role`, `model`, `content`,
`stop_reason` and `usage`), `uuid`, `parentUuid`, `sessionId`, `timestamp`,
`cwd`, `version`, `userType`, `isSidechain`. Tool results are `tool_result`
blocks in user lines. A Stop hook's feedback is a user line with `isMeta`.
A compaction writes a `system` line with `subtype: "compact_boundary"`
(`compactMetadata`: `trigger`, `preTokens`, `summaryAttempts`, the requests
made for the handoff record, and `fallback`, true when neither gave a usable
record) followed by the carried message as a user line with
`isCompactSummary`. A harness notice (`--budget-notice`) is a `system` line
with `subtype: "harness_notice"`, its text in `content` and the message as
sent (`role: "system"`) in `message`: a line of the harness's own, never a
user line, so no reader takes it for the operator's prompt or the user's
words.

The request log (`--request-log`) opens with a header line, `purpose`
`session`, carrying `session_id`, `model`, `context_limit`,
`compact_threshold` (the prompt size at which the session compacts),
`budget_notice` and `persistence_note` (the two flags). Then
it has one line per API request: `time`,
`purpose` (`turn` or `compaction`), `latency_ms` (the whole request, retries
included), `status` (the last HTTP status), `retries`, the four usage
fields, `prompt_tokens` (the three input fields together), `stop_reason`,
`tool_calls` (in the reply), `image_parts` (in the request),
`request_bytes`, `cost_usd`, `request_id`, `rate_limit` (the response's
`anthropic-ratelimit-*` and `retry-after` headers, names lower-cased),
`waited_ms` (the retry delays slept), `retried_statuses` (the status of each
retried attempt, 0 for a network or stream error), and `error` for a failed
one. The scripted backend writes the last three empty. A compaction line
adds `attempt` (1, or 2 for the retry), `rejected` (why the record could not
be carried, or null), `outcome` (`summary`, `retry` or `fallback`) and the
running counts `compactions`, `summaries_rejected` and
`compaction_fallbacks`.

Neither log ever holds the API key: the key lives in the backend's request
headers and nowhere else.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from pathlib import Path
from typing import IO, Any

from . import __version__


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class JsonLines:
    def __init__(self, path: Path | None):
        self.path = path
        self._handle: IO[str] | None = None
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._handle = path.open("a", encoding="utf-8")

    def write(self, record: dict[str, Any]) -> None:
        if self._handle is None:
            return
        self._handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._handle.flush()

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None


class Transcript(JsonLines):
    def __init__(self, path: Path | None, *, session_id: str, cwd: Path):
        super().__init__(path)
        self.session_id = session_id
        self.cwd = str(cwd)
        self.parent: str | None = None

    def line(self, kind: str, **fields: Any) -> str:
        ident = str(uuid.uuid4())
        self.write({
            "parentUuid": self.parent, "isSidechain": False, "userType": "external", "cwd": self.cwd,
            "sessionId": self.session_id, "version": f"assay-loop {__version__}", "type": kind,
            **fields, "uuid": ident, "timestamp": now(),
        })
        self.parent = ident
        return ident

    def user(self, content: Any, **extra: Any) -> str:
        return self.line("user", message={"role": "user", "content": content}, **extra)

    def assistant(self, message: dict[str, Any], request_id: str | None = None) -> str:
        extra = {"requestId": request_id} if request_id else {}
        return self.line("assistant", message=message, **extra)

    def compaction(self, pre_tokens: int, carried: Any, *, attempts: int = 1, fallback: bool = False) -> None:
        """The boundary line, then the user message the new list carries."""
        self.line(
            "system", subtype="compact_boundary", content="Conversation compacted", level="info",
            compactMetadata={"trigger": "auto", "preTokens": pre_tokens, "summaryAttempts": attempts, "fallback": fallback},
        )
        self.user(carried, isCompactSummary=True)

    def notice(self, content: list[dict[str, Any]]) -> str:
        """A harness notice: the harness's line, not a user's."""
        text = "\n".join(str(block.get("text") or "") for block in content)
        return self.line(
            "system", subtype="harness_notice", content=text, level="info",
            message={"role": "system", "content": content},
        )
