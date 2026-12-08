"""The command line, shaped so a job file can put it where `claude` was:

    assay-loop --model M [-p PROMPT] [--backend anthropic|openai|scripted]
        [--base-url URL] [--script FILE] [--effort LEVEL]
        [--thinking-display summarized|omitted] [--max-budget-usd USD]
        [--max-turns N] [--max-tokens N] [--context-limit TOKENS]
        [--transcript PATH] [--request-log PATH] [--output-format json|text]
        [--budget-notice] [--persistence-note]

The working directory is the run directory. Without `-p` the prompt is read
from stdin (the batch runner feeds it there too). `--base-url` defaults to
`ANTHROPIC_BASE_URL`, else the Claude API; the key comes from
`ANTHROPIC_API_KEY` and is never written anywhere: once read, it is taken
out of the environment the tools and the hooks inherit. `--context-limit` is the
context window the compaction threshold derives from (80% of it), by default
the model's own. `--budget-notice` adds a harness notice before each turn
that follows a user message (the spend against `--max-budget-usd`, the
context in use, and that earlier turns are condensed when it fills);
`--persistence-note` adds a paragraph on keeping at the work to the system
prompt (src/assay_loop/loop.py has both texts). Both are off by default. The
transcript and the request log must lie outside the
working directory. Everything is checked before the first request: a
problem is `ERROR | message` on stderr and exit status 2. The session's
report goes to stdout (`--output-format json`: the JSON object; `text`, the
default as for `claude -p`: the result's text), and the exit status is 0 for
`success`, 1 for an error ending, 128 plus the signal for a signal.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from . import __version__, prices
from .backends import BACKENDS, BackendOptions, LoopError, make_backend
from .loop import DEFAULT_MAX_TOKENS, Options, Session

KEY_VARIABLE = "ANTHROPIC_API_KEY"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DISPLAYS = ("summarized", "omitted")


def parser() -> argparse.ArgumentParser:
    out = argparse.ArgumentParser(
        prog="assay-loop",
        description="ASSAY's own player loop: a headless agent session in the working directory, in place of `claude -p`.",
    )
    out.add_argument("--model", help="the model id (required except with --backend scripted)")
    out.add_argument("-p", "--prompt", help="the prompt's text; read from stdin when absent")
    out.add_argument("--backend", default="anthropic", choices=sorted(BACKENDS), help="the model API (default anthropic)")
    out.add_argument("--base-url", help="the API's base URL (default ANTHROPIC_BASE_URL, else the Claude API)")
    out.add_argument("--script", type=Path, help="the replies of the scripted backend, a JSON file")
    out.add_argument("--effort", choices=EFFORTS, help="output_config.effort (default: the API's)")
    out.add_argument("--thinking-display", choices=DISPLAYS, help="thinking.display (default: the API's)")
    out.add_argument("--max-budget-usd", type=float, help="end the session once its spend reaches this many dollars")
    out.add_argument("--max-turns", type=int, help="end the session after this many turns")
    out.add_argument("--max-tokens", type=int, default=DEFAULT_MAX_TOKENS, help=f"max_tokens per reply (default {DEFAULT_MAX_TOKENS})")
    out.add_argument("--context-limit", type=int, help="the context window in tokens; compaction at 80%% of it (default: the model's)")
    out.add_argument("--transcript", type=Path, help="the transcript, JSONL in Claude Code's line shape, outside the working directory")
    out.add_argument("--request-log", type=Path, help="one JSON line per API request, outside the working directory")
    out.add_argument("--budget-notice", action="store_true",
                     help="before each turn after a user message, a harness notice: the spend, the cap, the context in use")
    out.add_argument("--persistence-note", action="store_true",
                     help="add the paragraph on keeping at the work over a long session to the system prompt")
    out.add_argument("--output-format", default="text", choices=("json", "text"), help="the report on stdout (default text)")
    out.add_argument("--version", action="version", version=f"assay-loop {__version__}")
    return out


def _outside(path: Path | None, cwd: Path, flag: str) -> Path | None:
    if path is None:
        return None
    resolved = Path(os.path.realpath(path.expanduser()))
    if resolved == cwd or cwd in resolved.parents:
        raise LoopError(f"{flag} {path} lies inside the working directory {cwd}; give a path outside it")
    return resolved


def options_from(args: argparse.Namespace, stdin_text: str | None) -> tuple[Options, BackendOptions]:
    cwd = Path(os.path.realpath(Path.cwd()))
    model = args.model or ("scripted" if args.backend == "scripted" else None)
    if not model:
        raise LoopError("--model is required")
    prompt = args.prompt if args.prompt is not None else stdin_text
    if not prompt or not prompt.strip():
        raise LoopError("no prompt: give -p TEXT or the prompt on stdin")
    for flag, value in (("--max-turns", args.max_turns), ("--max-tokens", args.max_tokens), ("--context-limit", args.context_limit)):
        if value is not None and value <= 0:
            raise LoopError(f"{flag} must be a positive number, not {value}")
    if args.max_budget_usd is not None and args.max_budget_usd <= 0:
        raise LoopError(f"--max-budget-usd must be positive, not {args.max_budget_usd:g}")
    if args.backend != "scripted" and args.script is not None:
        raise LoopError("--script goes with --backend scripted")
    options = Options(
        model=model, prompt=prompt, cwd=cwd, effort=args.effort, thinking_display=args.thinking_display,
        max_budget_usd=args.max_budget_usd, max_turns=args.max_turns, max_tokens=args.max_tokens,
        context_limit=args.context_limit, budget_notice=args.budget_notice, persistence_note=args.persistence_note,
        transcript=_outside(args.transcript, cwd, "--transcript"),
        request_log=_outside(args.request_log, cwd, "--request-log"),
    )
    backend = BackendOptions(
        base_url=args.base_url or os.environ.get("ANTHROPIC_BASE_URL") or None,
        script=args.script,
        api_key=os.environ.get(KEY_VARIABLE) or None,
    )
    return options, backend


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        stdin_text = None if args.prompt is not None else sys.stdin.read()
        options, backend_options = options_from(args, stdin_text)
        backend = make_backend(args.backend, backend_options)
    except LoopError as error:
        print(f"ERROR | {error}", file=sys.stderr)
        return 2
    if args.backend != "scripted" and not prices.known(options.model):
        print(f"WARN | {options.model} is not in the price table: no cost figure and no dollar cap", file=sys.stderr)
    # The key lives in the backend alone: the tools' shells and the hooks
    # inherit the environment, and a command that prints it would carry the
    # key into a tool result, the transcript and the next request.
    os.environ.pop(KEY_VARIABLE, None)
    report, code = Session(options, backend).run()
    if args.output_format == "json":
        print(json.dumps(report))
    else:
        print(report.get("result") or report.get("error") or "")
    return code
