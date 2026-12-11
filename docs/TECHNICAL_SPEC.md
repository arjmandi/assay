# ASSAY 2.0 technical specification (draft)

## 1. Status and scope of this draft

ASSAY 2.0 is not released. This draft describes the branch
`loop/base-1.5.1`: the 1.5.1 release, a commit adding a GAME_OVER guard to
the ARC-AGI-3 adapter (`bench/arcagi/adapter.py`), and a commit adding the
player loop (`src/assay_loop/`, `bin/assay-loop`), its tests, two runner
placeholders and a job file. The kernel's version string is still `1.5.1`;
the loop's is `0.1.0`. Markers:

- **[branch]**: on the branch `proposal/S1-loop-ending`, not merged.
- **[unverified]**: not checked against the code or the repository's
  documents; the reason follows.
- **[owner's records]**: a figure from the owner's run records, which sit
  outside the repository; this draft did not recompute it.

This draft points to, and does not repeat, `docs/ARCHITECTURE.md`,
`verify/JOURNAL_SPEC.md`, `verify/PREDICTION_GRAMMAR.md`, `GUIDE.md` and
`tools/eval/README.md` (whose section "The player loop" covers the flags).

## 2. System overview

**The kernel** (`src/assay/`, with the frame-world extra `src/assay_grid/`)
is the referee between a player and a world: a paid action is admitted only
with a prediction registered before it runs, the prediction is graded by
code against the world's response, the journal is hash-chained, and
behavior modules advise or demand declarations before actions. One daemon
per run owns the world session and alone spends; the `assay` command line is
its client over a Unix socket. The kernel makes no LLM calls.

**The player loop** (`src/assay_loop/`, new on this branch) is a headless
agent session that calls a model API and gives the model six tools. It
stands where `claude -p` stands in a job file's `player.command`, so a job
runs a model with no Claude Code process in between. Standard library only,
it imports nothing from `assay` or `assay_grid` and reaches the world by
shell commands through the launcher the `ASSAY` variable names.

**The evaluation runner** (`tools/eval/`, not part of the kernel, importing
nothing from `assay`) plays a design (worlds times arms times seeds) from a
job file: it acts as the operator (`assay start`, `assay stop`, the owner
token), launches the player for each session, and writes results.

| Boundary | Who starts it | What crosses it |
|---|---|---|
| runner and kernel | the runner runs `assay start` and `assay stop` | registry, adapter, owner token file (outside the run directory), `ASSAY_ANCHOR_DIR`; afterwards the runner reads the run's files |
| runner and loop | the runner starts `bin/assay-loop` in the run directory | argv from `player.command`, the prompt (as `-p` and on stdin), the runner's environment plus `ASSAY` and `ASSAY_ANCHOR_DIR`; back, the JSON report on stdout and the exit status |
| loop and model | the loop | Messages API requests with the key in `x-api-key`; streamed replies |
| loop and kernel | the model's Bash calls | `$ASSAY` commands; their printed receipts come back as tool results |

## 3. The kernel contract, in brief

Unchanged on this branch. One directory is one run, with its state under
`.assay/`; the daemon is the only writer of the journal and its chain
(`docs/ARCHITECTURE.md` section 1). A paid action without a prediction is
UNGATED and invalidates the run for scoring, `RESET` being the one exemption;
the chain starts from the seed `assay-chain-v1` (`verify/JOURNAL_SPEC.md`
sections 4 and 6). Predictions use the outcome forms of
`verify/PREDICTION_GRAMMAR.md`; agent-authored verifiers, extractors and
world models run only in the sandbox (`docs/ARCHITECTURE.md` section 8.5);
the frozen identifiers are in its section 5. Behavior modules (its section
2.5) are kernel modules; the optional modules of section 6 below are options
of the loop instead. The hooks under `hooks/` (its section 8.4) are scripts a
run directory's `.claude/settings.json` can declare; the loop runs them
(section 4.5).

## 4. The player loop

### 4.1 Launch and command line

`bin/assay-loop` runs `assay_loop.cli.main` under `python -I`: `ASSAY_PYTHON`
when it names Python 3.12 or newer, else the first such `python3`, else
`uv`; exit 126 when `ASSAY_PYTHON` is unusable, 127 when nothing is found.
The working directory is the run directory.

| Flag | Default | Meaning |
|---|---|---|
| `--model ID` | required except with `--backend scripted` | the model id |
| `-p`, `--prompt TEXT` | read from stdin | the prompt, sent as the first user message |
| `--backend NAME` | `anthropic` | `anthropic`, `openai`, `scripted` (4.2) |
| `--base-url URL` | `ANTHROPIC_BASE_URL`, else `https://api.anthropic.com` | the endpoint |
| `--script FILE` | none | the scripted backend's replies |
| `--effort LEVEL` | not sent | `low`, `medium`, `high`, `xhigh`, `max` |
| `--thinking-display MODE` | not sent | `summarized` or `omitted` |
| `--max-budget-usd USD` | no cap | end the session once its spend reaches it |
| `--max-turns N` | no cap | end the session after N turns |
| `--max-tokens N` | 64,000 | `max_tokens` per reply |
| `--context-limit TOKENS` | the model's window | compaction at 80% of it (4.6) |
| `--transcript PATH`, `--request-log PATH` | none | the logs (4.8), outside the working directory |
| `--budget-notice`, `--persistence-note` | off | 4.6 |
| `--output-format FMT` | `text` | `json` (the report) or `text` (its result text) |
| `--version` | | prints `assay-loop 0.1.0` |

Everything is checked before the first request (`cli.options_from`):
missing model or prompt, a non-positive number, `--script` without the
scripted backend, a log path inside the working directory, a backend that
cannot start; each prints `ERROR | message` on stderr and exits 2. A value
outside a flag's choices is refused by `argparse`, exit 2 in its own usage
format. A model not in the price table gets a `WARN |` line (no cost figure,
no dollar cap) and the session runs.

### 4.2 Backends and the request

`backends.BACKENDS` registers `anthropic` (the Messages API over `urllib`,
streaming; the only backend that reaches a model), `openai` (registered, but
it refuses at start, "the openai backend is not implemented in this build",
exit 2) and `scripted` (replies from a JSON file, for the tests). The module
docstring of `src/assay_loop/backends.py` is the interface a new backend
implements. The request body (`backends.anthropic_body`): `model`,
`max_tokens`, `stream: true`, `system`, `tools`, `messages`; `tool_choice:
{"type": "none"}` on a compaction request only; for the models in
`prices.ADAPTIVE` (every priced model but `claude-haiku-4-5`) and unknown
ones, `thinking: {"type": "adaptive"}` (with `display` when given) and
`output_config.effort` when given. No sampling parameter, no
`budget_tokens`; two 5-minute cache breakpoints (the system block, the last
block of the last message); `anthropic-version: 2026-10-21`. The system
prompt (`loop.system_prompt`) holds the mechanics only, among them "The
session ends when you reply without calling a tool."

### 4.3 Tools

Claude Code's names and input fields (`tools.TOOL_DEFINITIONS`); a tool error
is a result with `is_error`, never an exception out of the session.

| Tool | Behavior |
|---|---|
| Bash | `$SHELL` when bash or zsh, else bash; keeps its working directory between calls (moved back when it ends outside the run directory), not its variables; timeout 120 s by default, 600 s at most, then the process group is killed; output cut at 30,000 characters; a non-zero exit is an error result |
| Read | numbered lines, 2,000 by default; PNG, JPEG, GIF, WebP as image blocks (refused above 3,750,000 bytes); not confined to the run directory |
| Glob | matching files, newest first, at most 100 |
| Grep | Python regular expressions over text files, `.git` skipped |
| Write, Edit | confined to the run directory through realpath; an existing file must have been read in the session and be unchanged since |

### 4.4 Turns and how a session ends

A turn is one request and its reply; a compaction request is not a turn.
The message list is append-only. After each reply: `refusal` ends the
session; `max_tokens` runs none of the cut reply's tool calls and asks the
model to continue in smaller pieces; tool calls run in order and their
results return in one user message; a reply without a tool call runs the
Stop hooks, and the session ends with `success` unless one blocks. Before
each request the loop checks, in order, the dollar budget, the turn cap and
the compaction threshold. SIGTERM, SIGINT or SIGHUP kills the running Bash
command's process group and ends the session.

### 4.5 The hook protocol

`hooks.py` reads `<cwd>/.claude/settings.json` once at the start (no file,
no hooks) and runs the `type: "command"` entries of `Stop`, `PreToolUse` and
`PostToolUse` through the shell in the run directory, with the inherited
environment plus `CLAUDE_PROJECT_DIR`, the hook JSON on stdin (fields in the
module docstring) and the entry's timeout (default 600 s). A hook blocks
with exit status 2, with `{"decision": "block"}` on stdout, or, for
PreToolUse, with `permissionDecision: "deny"`; anything else lets the action
go on. A blocked stop becomes a user message `Stop hook feedback:`, one line
per blocking hook; after 8 consecutive blocked stops with no tool call
between them the next block is overridden (`CLAUDE_CODE_STOP_HOOK_BLOCK_CAP`
changes the 8). A refused tool call becomes an error result; PostToolUse
output is not shown. The batch runner writes no `.claude/settings.json`, so
a batch session runs with no hook.

### 4.6 The budget notice, the persistence note, compaction

The two flags are off by default and are the loop's own text
(`loop.budget_notice`, `loop.PERSISTENCE_NOTE`). `--budget-notice` puts a
`role: "system"` message, labelled as the harness's, before each turn that
follows a user message: the dollars spent, the cap and what is left (with a
cap and a price), the context in use against the limit, and that earlier
turns are condensed when it fills. `--persistence-note` adds a paragraph on
keeping at a long task to the system prompt. Neither names a world or an
ASSAY command.

The context limit is `--context-limit`, else `prices.window`: 1,000,000
tokens for every priced model except `claude-haiku-4-5` (200,000), and
200,000 for an unknown model. When the previous request's prompt (its three
input token fields) reaches 80% of the limit, the same model, with tool
calls disallowed, is asked for a handoff record under five headings
(`loop.COMPACT_HEADINGS`).
A record that is empty, opens by declining, is under 1,500 characters, lacks
a heading or comes with stop reason `refusal` is asked for once more. The
list then restarts from the first prompt plus one user message: the record,
or after two rejections a fallback note naming the transcript. No thinking
block crosses a compaction.

### 4.7 The dollar budget, the key, retries

Spend is priced per request from `prices.PRICES`. Claude Haiku 5.5 has two
rate cards: up to 100,000 prompt tokens $0.10 input and $0.50 output per
million, above that $0.50 and $2.50; cache reads 0.1 times input unless the
table names another rate, cache writes 1.25 times. **[unverified]** The
rates were not checked against the provider's current list. The budget is
checked before each request, so the last request can pass the cap by its
own cost.

The key comes from `ANTHROPIC_API_KEY` and is removed from the process
environment before the session starts (`cli.main`), so tools and hooks do
not inherit it (`tests/test_loop_backend.py`,
`test_the_tools_never_see_the_key`). Neither log holds it.

Retries: HTTP 408, 409, 429 and 5xx, retryable stream errors, a stream that
ends early, and network errors; up to 10 retries, exponential backoff from
1 s capped at 60 s, with jitter. A `retry-after` up to 60 s is honoured; a
longer one ends the retries. When they run out the error says "the API kept
refusing: rate limit, overload or network", which the runner's
`looks_rate_limited` reads as a usage limit: the queue pauses and the
session does not count. None of these numbers is a flag.

### 4.8 Logs, report, exit codes, tests

The transcript is JSONL in Claude Code's line shape, with `system` lines for
compaction boundaries and harness notices; the request log is JSONL, a
`session` header and then one line per API request (usage, cost, latency,
status, retries, rate-limit headers, the wait). Every field is in the
docstring of `src/assay_loop/transcript.py`. The report on stdout has the
shape `claude -p --output-format json` prints (fields in the docstring of
`src/assay_loop/loop.py`): `subtype` (`success`, `error_max_turns`,
`error_max_budget_usd`, `error_during_execution`), `result` (the final text
on success, else empty), `num_turns`, `total_cost_usd` (null without a
price), `usage`, the compaction counts, the two flags, and on an error
`error` and `api_error_status`.

| Exit status | When |
|---|---|
| 0 | `success` |
| 1 | turn cap, dollar budget, refusal, backend failure |
| 2 | a command-line problem, before any request |
| 128 + N | ended by signal N |
| 126, 127 | `bin/assay-loop` found no usable interpreter |

`tests/test_loop_tools.py`, `tests/test_loop_backend.py` (a local stand-in
for the Messages API), `tests/test_loop_session.py` (the scripted backend,
the hooks, the 1.5.1 Stop gate and PreToolUse hook, compaction at a small
limit) and `tests/test_loop_runner.py` (a batch queue with the loop to a WIN
on the counter example). No test calls a model. The loop is not among the
distribution's packages (`pyproject.toml`: `assay`, `assay_grid`) nor in
the strict mypy set; it runs from a checkout through `bin/assay-loop`.

## 5. The evaluation runner and the loop

`tools/eval/README.md` is the manual. The batch mode reads from a job file
`name`, `adapter`, `concurrency`, `max_sessions`, `max_hours`,
`player.model`, `player.command`, `worlds` (`id`, `levels`, `budget`,
`registry`, `pass_seed`), `arms` (`name`, `prompt`, `constitution`,
`registry`, `registry_overlay`, `model`) and `seeds`. Placeholders in
`player.command`: `{model}`, `{prompt}`, `{prompt_file}`, `{run_dir}`,
`{world}`, `{job}`, `{seed}`, `{assay}`, `{repo}`, `{python}`, and two this
branch adds for the loop's logs, `{state_dir}` and `{session}`.
`bench/arcagi/jobs/loop-haiku-5-5-l151.json` uses them for the log paths and
passes `--effort medium --thinking-display summarized --max-budget-usd 15
--budget-notice --persistence-note`.

Each session: `assay start` (which resumes an existing run), then the player
under the `max_hours` wall clock. WIN, or paid actions at the world's budget
(`CAP`), finishes the job; otherwise it is relaunched up to `max_sessions`,
then reported `SESSIONS_EXHAUSTED` (the other outcomes: `STOPPED`,
`START_FAILED`). A new session has a new message list; the player prompt
(`tools/eval/prompts/e1_player.md`) has it read `.assay/NOTES.md` as its
inherited state. Dollars and tokens in `results.jsonl` come from the loop's
report. No test runs the loop under the session mode (`python3 -m tools.eval
session`, which takes a player template after `--`); whether it works there
is **[unverified]**.

## 6. Optional modules

An optional module is an option of the player loop, with its support files,
that a job turns on for the models that need it; off by default. One so far.

### 6.1 The end check for smaller models [branch]

Owner's decision, 2026-12-09: the change known as S1 ("the loop owns the
ending") is not part of the core of 2.0; it is offered as this module: the
loop's `--end-check COMMAND`, the check `tools/eval/end_check.py`, and the
prompt `tools/eval/prompts/s1_player.md`.

What the loop does (S1 branch, `src/assay_loop/loop.py` and `cli.py`). The
command is split like a shell line; its first word must be an executable,
checked before the first request (else exit 2). On a reply without a tool
call it runs without a shell, in the run directory, stdin from `/dev/null`,
with 60 s to answer. Exit 0 lets the session end by the usual path (the Stop
hooks, then the report). Exit 3 holds it: the first non-empty line of its
stdout (or a default line of the loop's own) goes back as one user message,
no Stop hook runs for that reply, and the session goes on. Any other status,
a timeout or a failure to start is a broken check: the session proceeds as
without the flag and the report keeps the reason. There is no limit on
consecutive holds; only the dollar budget, `--max-turns` and the runner's
wall clock end a held session. With the flag, the system prompt says a reply
without a tool call ends the session only when its end condition is met. The
report gains `end_check`, `end_checks`, `end_check_holds`, `end_check_ends`,
`end_check_broken` and `end_check_problem` (null or 0 without the flag); the
transcript, a `system` line per run of the check (`subtype: "end_check"`).

`tools/eval/end_check.py` reads the run with the Stop gate's reading code
(`hooks/stop_gate.py`, loaded by path) and none of the gate's releases. It
exits 0 when the journal's last event is WIN, when the paid actions reach
the registry's `budget.actions` or the reported spend its `budget.usd`, when
the run has no readable journal, or when the run's daemon is gone
(`.assay/broker.json` missing, not READY, or naming a pid that is not this
run's `broker_server`). Otherwise it exits 3 with: "The game is not won yet
and N of CAP paid actions are used. Every level can be won, so if one looks
impossible, one of your assumptions is wrong, and testing it is the next
step. Go on playing." `s1_player.md` differs from `e1_player.md` in two
lines: the budget line drops "or judge the game unfinishable" and says every
level can be won, that the session ends at a win, the action cap or the
dollar budget, and that a reply without a command does not end it; the
final message is for a win or the cap. The branch's job
`bench/arcagi/jobs/loop-haiku-5-5-s1.json` uses that prompt, the check,
`--max-budget-usd 5` and `max_sessions` 1.

When to use it: with smaller models that end games early with budget left
(section 8.1), together with the prompt wording; not with models that do not
show that behavior. It holds the player in the game from outside and does
not give it a new idea to test, so it is an aid for a model that is weak in
ideation, not a change to how any model reasons. As measured (7.2) it removes the early exit but does not
by itself raise the score, and it needs a limit on consecutive holds, not
built yet, before it is recommended.

## 7. Measured results

All figures are **[owner's records]**. RHAE is the benchmark's per-game
score averaged over games (`bench/arcagi/rhae.py` has the formula). All
runs: ASSAY 1.5.1, Claude Haiku 5.5, medium effort, ARC-AGI-3 public games.
The loop passes ran with the GAME_OVER guard. Of the Claude Code passes,
2026-10-25 was the Haiku arm of a two-model run, six players at a time, and
the guard was added while it ran; 2026-11-21 a and b are the passes the l151
job file calls varh0a and varh0b, four players at a time, with the guard.

### 7.1 The base: Claude Code and the loop

| Run | Player | Mean RHAE | Wins |
|---|---|---|---|
| 2026-10-25 | Claude Code | 39.89 | 5 |
| 2026-11-21 a | Claude Code | 29.22 | 3 |
| 2026-11-21 b | Claude Code | 35.78 | 4 |
| the three passes | Claude Code | mean 34.96, spread 10.7 | |
| 2026-12-08 | the loop | 42.33 | 5 |

The loop pass of 2026-12-08: 106 levels (61 in session 1, 45 in sessions 2
and 3), 7,828 paid actions, 70 sessions, $46.72, 5,587 requests, all HTTP
200, 0 retries, 98.0% of input read from the cache, 0 compactions (largest
prompt 485,153 tokens against the 800,000 threshold), wall time 3 h 52 min.

### 7.2 The end-check module

One pass, 2026-12-09, over the 20 games the loop pass had lost: one session
per game, $5 per game, against the loop pass on the same 20 games. The pass
used a copy of the branch's job file with the world list cut to those 20
games; the copy sits with the run data, outside the repository.

| Measure | Loop without the check | Loop with the check |
|---|---|---|
| Mean RHAE | 30.79 | 28.12 |
| Wins | 0 | 2 (ft09, tr87) |
| Levels | 67 | 59 |
| Paid actions | 6,343 | 11,010 |
| Paid actions per level cleared | 95 | 187 |
| Game overs | 4 | 35 |
| Cost | $36.17 | $85.98 |

Per-game RHAE difference: mean -2.7, standard error 5.6; 5 games up, 7 down,
8 equal. tr87 had not been won in any of the four 1.5.1 passes. No game was
lost with both budgets left: 16 ended at the dollar budget, 2 at the action
cap. The check ran 1,887 times: 1,883 holds, 4 ends, 0 broken. In most games
that ended at the dollar budget the player stopped acting before the money
ran out and answered each note with another reply without a command: 1,390
of 5,746 replies came after the game's last command, and about $26 of the
$86 was spent after it. The pass also changed the session count (one instead
of three) and the dollar budget, so it does not isolate the module's effect.

### 7.3 Changes measured and not adopted

**Level summaries and a stall note.** Built on a branch off this one and
never merged. After each rise of the progress count the loop asked the
player for a summary of the stretch just completed and carried the summaries
into the later sessions; a check after each turn counted the output tokens
since the last rise and, past 50,000, sent one note asking for an audit of
what had not been tried. Two passes over the 20 games the loop pass had
lost, three sessions per game, against the loop pass on the same games (the
four 1.5.1 passes span 24.34 to 30.79 there):

| Measure | Loop pass | Summaries and stall note, 2026-12-09 | Summaries alone, 2026-12-10 |
|---|---|---|---|
| Mean RHAE | 30.79 | 12.67 | 13.09 |
| Levels | 67 | 37 | 37 |
| Levels gained in session 1, 2, 3 | 37, 22, 8 | 11, 16, 10 | 17, 13, 7 |
| Median output tokens, session 1 | 120,648 | 52,508 | 66,230 |
| Cost | $36.17 | $9.57 | $14.02 |

In the pass with summaries alone, play up to the first level clear matched
the loop pass: a median of 30 paid actions and 30,545 output tokens to the
first clear, against 28 and 29,964. After the first summary exchange the
player produced a median of 28,078 more output tokens in that session,
against 95,480, and 3 of 13 sessions went on to a second level, against 11
of 16. The player's replies do not name the summary request as a reason to
stop; the evidence is the change in behaviour. The change was removed on
2026-12-10.

**Compaction at a 105,000-token limit.** One 25-game pass, 2026-12-10: the
l151 job with `--context-limit 105000`, so that almost no request crosses
the 100,000-token price step. Against the loop pass of 2026-12-08:

| Measure | Loop pass | With the limit |
|---|---|---|
| Mean RHAE | 42.33 | 16.74 |
| Wins | 5 | 0 |
| Levels | 106 | 57 |
| Paid actions | 7,828 | 7,903 |
| Cost | $46.72 | $7.24 |
| Compactions | 0 | 90 |

Of the 90 compactions, the first handoff record was rejected 30 times; the
second was accepted 24 times and the fallback note was used 6 times. Seven
of the 25 first sessions ended before the prompt reached the threshold
(none in the loop pass), and 19 of the 75 sessions mention the context
filling in their last messages. In the loop pass 79 of the 106 levels were
cleared with the prompt already above 84,000 tokens. The pass does not
separate the two candidate causes: the notice stating the limit, and
knowledge lost when turns are condensed.

## 8. Limitations

Figures in this section are **[owner's records]**.

### 8.1 Smaller or weaker models give up early

On ASSAY 1.5.1 with Haiku 5.5, in four 25-game passes on the ARC-AGI-3
public games (one with the loop, three with Claude Code), every lost game
was ended by the player itself with action budget left: 20 of 25 games in
the loop pass, and 20, 22 and 21 in the three Claude Code passes; no game
reached the 1,500-action cap. The player ends a game when it has no further
idea to test, so this is a limit of the model's ideation that shows at the
exit, strongest in smaller models. Remedies exist; none is a complete fix:

1. The end-check module (section 6.1) **[branch]**: removes the early exit
   but, in the one measured pass (7.2), did not raise the score.
2. Prompt and manual wording: no "judge the game unfinishable" exit in the
   player prompt, and the statement that every level can be won (what
   `s1_player.md` changes against `e1_player.md`); `CONSTITUTION.md` can
   carry the same guidance. Not measured on its own.
3. More sessions per game, each a fresh session that starts from the notes.
   In the loop pass, 61 of the 106 levels came in session 1 and 45 in
   sessions 2 and 3.

A message from the harness in the middle of play can trigger the same exit.
In three passes (7.3) a stall note, a summary request after each level and
a budget notice stating a 105,000-token context limit were each followed by
earlier session endings and a score below half of the base's. A change that
adds such a message has to report session length and levels after the
message, against the base.

**8.2 Parity with Claude Code rests on one pass.** The loop's 42.33 and
5 wins are one pass inside the 10.7-point spread of the three Claude Code
passes: the same range, not an improvement. The loop played about 20% more
paid actions than the basis passes; the cause is not measured.

**8.3 One model, one benchmark.** The loop has been measured only with
Haiku 5.5 on the 25 ARC-AGI-3 public games.

**8.4 One model backend.** Only the Anthropic Messages API backend reaches a
model. `--backend openai` is accepted by the parser and refuses at start
with exit 2; an OpenAI-compatible backend is deferred. `scripted` is for the
tests.

**8.5 Compaction costs score at a low limit and is untested at the
default.** At the default limit no live session has reached the threshold:
the largest prompt seen was 528,931 tokens against 800,000. With
`--context-limit 105000` the path ran 90 times in one pass (7.3) and the
score fell from 42.33 to 16.74; whether the stated limit or the condensing
caused the loss is not separated. The path also has unit tests
(`tests/test_loop_session.py`).

**8.6 The shell tool is not sandboxed.** Bash runs as the player's user,
with the loop's file and network access and none of the kernel's sandbox
(`docs/ARCHITECTURE.md` section 8.5). The loop removes `ANTHROPIC_API_KEY`
from its own environment before the first tool runs, so a command does not
inherit the key; every other variable is passed on. **[unverified]** Whether
a command can recover the key from the environment the loop or the runner
was started with (through `ps` or `/proc`) was not tested;
`docs/ARCHITECTURE.md` section 8.5 notes that macOS exposes the exec-time
environment of a same-user process. Read is not confined either, and a batch
run installs no PreToolUse hook, so the loop does not enforce the prompt's
limits on what the player may read.

**8.7 No memory limit on tool commands.** A player's helper script can use a
lot of memory: one reached a 34 GB footprint in the loop pass of
2026-12-08. Neither the
loop (`src/assay_loop/tools.py` sets no resource limit) nor the runner sets a
memory or CPU limit on what the player runs; the only bound is Bash's
per-call timeout (120 s by default, 600 s at most).

## 9. Planned changes (to be filled)

The changes 2.0 will carry are still to be chosen, built and measured, and
will be listed here as each is decided.
