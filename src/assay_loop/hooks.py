"""The Claude Code hooks a run directory declares, run by Claude Code's
protocol, so the Stop gate (and the kernel's PreToolUse hook, when a run has
it) applies to this loop unchanged.

The hooks come from `<cwd>/.claude/settings.json`, read once at the start of
the session (Claude Code also takes its snapshot at startup):
`hooks.<Event>[]` entries, each with an optional `matcher` (a regular
expression over the tool name, matched whole; absent, empty or `*` matches
every tool) and `hooks[]`, of which the `type: "command"` ones run. A command
runs through the shell in the session's directory with the inherited
environment plus `CLAUDE_PROJECT_DIR`, the hook's JSON on stdin and the
entry's `timeout` in seconds (default 600, Claude Code's default for command
hooks). The JSON carries `session_id`, `transcript_path`, `cwd`,
`permission_mode` (`acceptEdits`, the benchmark jobs' mode) and
`hook_event_name`, and per event: for Stop `stop_hook_active` (true once a
Stop hook has blocked in this session) and `last_assistant_message` (the
text of the reply that tried to stop); for PreToolUse `tool_name`,
`tool_input` and `tool_use_id`. A hook blocks with exit status 2 (its stderr
is the reason) or with stdout JSON `{"decision": "block", "reason": ...}`,
or for PreToolUse `hookSpecificOutput.permissionDecision` `deny`. Any other
outcome, a timeout or a failure to start among them, lets the action go on.

What the model sees. A blocked stop is a user message `Stop hook
feedback:\\n[<command>]: <reason>`, one line per blocking hook: the form the
repository's comparison mode found in Claude Code's own stream
(tools/eval/compare.py counts it), so analysis keyed on it reads this loop's
transcripts too. Claude Code's documentation does not give the wording. A
blocked tool call is an error result `PreToolUse:<tool> hook error:
<reason>`, a wording of this loop's own. PostToolUse hooks run for their side
effects; their output is not shown to the model in this build.

`STOP_BLOCK_CAP` is Claude Code's cap on consecutive continuations: after
the Stop hooks have continued the session eight times in a row with no tool
call in between, the next block is overridden and the session ends.
`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP` changes it, as it does for Claude Code.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

DEFAULT_TIMEOUT_SECONDS = 600
STOP_BLOCK_CAP = 8
PERMISSION_MODE = "acceptEdits"


@dataclasses.dataclass(frozen=True)
class HookCommand:
    command: str
    timeout: float
    matcher: str


@dataclasses.dataclass(frozen=True)
class Outcome:
    command: str
    blocked: bool
    reason: str
    exit_code: int | None


def load_hooks(cwd: Path) -> dict[str, list[HookCommand]]:
    """The command hooks per event from `<cwd>/.claude/settings.json`; an
    unreadable file means no hooks."""
    try:
        settings = json.loads((Path(cwd) / ".claude" / "settings.json").read_text())
    except (OSError, ValueError):
        return {}
    events = settings.get("hooks") if isinstance(settings, dict) else None
    if not isinstance(events, dict):
        return {}
    out: dict[str, list[HookCommand]] = {}
    for event, entries in events.items():
        if not isinstance(event, str) or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
                continue
            declared = entry.get("matcher")
            matcher = declared if isinstance(declared, str) else ""
            for item in entry["hooks"]:
                if not isinstance(item, dict) or item.get("type") != "command":
                    continue
                command = item.get("command")
                if not isinstance(command, str) or not command.strip():
                    continue
                timeout = item.get("timeout")
                seconds = float(DEFAULT_TIMEOUT_SECONDS)
                if isinstance(timeout, (int, float)) and not isinstance(timeout, bool) and timeout > 0:
                    seconds = float(timeout)
                out.setdefault(event, []).append(HookCommand(command=command, timeout=seconds, matcher=matcher))
    return out


def stop_block_cap() -> int:
    value = os.environ.get("CLAUDE_CODE_STOP_HOOK_BLOCK_CAP", "")
    try:
        cap = int(value)
    except ValueError:
        return STOP_BLOCK_CAP
    return cap if cap >= 0 else STOP_BLOCK_CAP


def matches(matcher: str, tool_name: str) -> bool:
    if matcher in ("", "*"):
        return True
    try:
        return re.fullmatch(matcher, tool_name) is not None
    except re.error:
        return matcher == tool_name


def run_hook(hook: HookCommand, payload: dict[str, Any], cwd: Path, event: str) -> Outcome:
    """One hook process by the protocol above."""
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(cwd)}
    try:
        done = subprocess.run(
            hook.command, shell=True, cwd=cwd, env=env, input=json.dumps(payload), capture_output=True,
            text=True, timeout=hook.timeout,
        )
    except (subprocess.TimeoutExpired, OSError):
        return Outcome(command=hook.command, blocked=False, reason="", exit_code=None)
    if done.returncode == 2:
        stderr = done.stderr.strip()
        return Outcome(command=hook.command, blocked=True, reason=stderr or "No stderr output", exit_code=2)
    if done.returncode != 0:
        return Outcome(command=hook.command, blocked=False, reason="", exit_code=done.returncode)
    text = done.stdout.strip()
    if text.startswith("{"):
        try:
            answer = json.loads(text)
        except ValueError:
            answer = None
        if isinstance(answer, dict):
            if answer.get("decision") == "block":
                return Outcome(
                    command=hook.command, blocked=True, reason=str(answer.get("reason") or "Blocked by hook"), exit_code=0,
                )
            specific = answer.get("hookSpecificOutput")
            if event == "PreToolUse" and isinstance(specific, dict) and specific.get("permissionDecision") == "deny":
                reason = specific.get("permissionDecisionReason") or answer.get("reason") or "Blocked by hook"
                return Outcome(command=hook.command, blocked=True, reason=str(reason), exit_code=0)
    return Outcome(command=hook.command, blocked=False, reason="", exit_code=0)


class Hooks:
    def __init__(self, cwd: Path, *, session_id: str, transcript_path: str):
        self.cwd = Path(cwd)
        self.session_id = session_id
        self.transcript_path = transcript_path
        self.declared = load_hooks(self.cwd)

    def base(self, event: str) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "transcript_path": self.transcript_path,
            "cwd": str(self.cwd),
            "permission_mode": PERMISSION_MODE,
            "hook_event_name": event,
        }

    def pre_tool_use(self, tool_name: str, tool_input: Any, tool_use_id: str) -> str | None:
        """The reason the call is denied, or None."""
        payload = {**self.base("PreToolUse"), "tool_name": tool_name, "tool_input": tool_input, "tool_use_id": tool_use_id}
        for hook in self.declared.get("PreToolUse", []):
            if matches(hook.matcher, tool_name):
                outcome = run_hook(hook, payload, self.cwd, "PreToolUse")
                if outcome.blocked:
                    return f"PreToolUse:{tool_name} hook error: {outcome.reason}"
        return None

    def post_tool_use(self, tool_name: str, tool_input: Any, tool_use_id: str, response: Any) -> None:
        payload = {
            **self.base("PostToolUse"), "tool_name": tool_name, "tool_input": tool_input,
            "tool_response": response, "tool_use_id": tool_use_id,
        }
        for hook in self.declared.get("PostToolUse", []):
            if matches(hook.matcher, tool_name):
                run_hook(hook, payload, self.cwd, "PostToolUse")

    def stop(self, *, stop_hook_active: bool, last_assistant_message: str) -> list[Outcome]:
        """Every Stop hook's outcome; the stop is blocked when any blocked."""
        payload = {
            **self.base("Stop"), "stop_hook_active": stop_hook_active,
            "last_assistant_message": last_assistant_message,
        }
        return [run_hook(hook, payload, self.cwd, "Stop") for hook in self.declared.get("Stop", [])]


def stop_feedback(outcomes: list[Outcome]) -> str:
    """The user message a blocked stop adds."""
    lines = [f"[{outcome.command}]: {outcome.reason}" for outcome in outcomes if outcome.blocked]
    return "Stop hook feedback:\n" + "\n".join(lines)
