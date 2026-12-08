"""assay_loop: ASSAY's own player loop, a stand-in for `claude -p`.

A standard-library program that talks to a model API, offers the six tools a
Claude Code player gets in the benchmark runs (Bash, Read, Glob, Grep, Write,
Edit, with Claude Code's names and input fields), runs the Stop hooks the run
directory's `.claude/settings.json` declares, and prints one JSON report in
the shape of `claude -p --output-format json`, so a job file can put it in
`player.command` in place of `claude`.

The modules: `cli` (the command line), `loop` (the session: the message
list, the turns, compaction, the budget, the ending), `tools` (the six
tools), `backends` (the model backends behind one interface), `prices` (the
price table and the context windows), `hooks` (the Claude Code hook
protocol), `transcript` (the transcript and the request log). It imports
nothing from `assay` or `assay_grid`: the player reaches the world through
the launcher the `ASSAY` variable names, as a Claude Code player does.
"""

__version__ = "0.1.0"
