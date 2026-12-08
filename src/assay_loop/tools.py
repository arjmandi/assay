"""The six tools, with the names and input fields Claude Code gives them, so a
transcript of this loop reads like a Claude Code one (analysis keyed on
`name == "Bash"` and `input.command` keeps working).

- Bash (`command`, `timeout` in milliseconds, `description`): the command
  runs through the shell (`$SHELL` when it is bash or zsh, else bash) in the
  inherited environment, which carries `ASSAY`, starting in the directory the
  previous call ended in (the run directory at first; the working directory
  persists, the shell's variables do not; a call that ends outside the run
  directory tree is moved back to the run directory, and the result says
  so). Default timeout 120 s, maximum
  600 s; on timeout the command's whole process group is killed. stdout then
  stderr; past 30,000 characters the output is cut at a line and a notice
  says how many lines were left out. A non-zero exit is an error result that
  begins `Exit code N`, then stderr, then stdout.
- Read (`file_path`, `offset`, `limit`): numbered lines, cat -n style (the
  number right-aligned in six columns, a tab, the line), 2,000 lines from the
  first by default, lines past 2,000 characters cut. A PNG, JPEG, GIF or WebP
  file is returned as an image block, so the model sees the picture (one past
  3.75 MB is refused: the API would refuse the request). Not
  confined: Claude Code's Read is allowed everywhere in the benchmark jobs.
- Glob (`pattern`, `path`): matching files, newest first, at most 100.
- Grep (`pattern`, `path`, `glob`, `type`, `output_mode` (`files_with_matches`
  by default, `content`, `count`), `-i`, `-n`, `-A`, `-B`, `-C`,
  `head_limit`, `multiline`): Python regular expressions over the text files
  under the path, `.git` skipped.
- Write (`file_path`, `content`) and Edit (`file_path`, `old_string`,
  `new_string`, `replace_all`): confined to the run directory tree, through
  realpath, and an existing file must have been read in this session and not
  changed since, as Claude Code requires. Edit needs a unique `old_string`
  unless `replace_all`.

A relative `file_path` or `path` is taken against the run directory. A tool
error is a result with `is_error`, never an exception out of `run`.
"""

from __future__ import annotations

import base64
import dataclasses
import fnmatch
import os
import re
import signal
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

BASH_DEFAULT_TIMEOUT_MS = 120_000
BASH_MAX_TIMEOUT_MS = 600_000
BASH_MAX_OUTPUT = 30_000
KILL_GRACE_SECONDS = 2.0
# How long the pipes of a killed command may stay open (a grandchild that left
# the process group) before the output read so far is taken as it is.
DRAIN_SECONDS = 5.0
READ_DEFAULT_LINES = 2000
READ_MAX_LINE = 2000
READ_MAX_CHARACTERS = 100_000
# The API refuses an image above 5 MB of base64; a file past this many bytes
# would fail the whole request, so Read refuses it instead.
READ_MAX_IMAGE_BYTES = 3_750_000
GLOB_MAX_RESULTS = 100
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp"}
GREP_TYPES = {
    "py": (".py", ".pyi"), "js": (".js", ".mjs", ".cjs", ".jsx"), "ts": (".ts", ".tsx"), "json": (".json",),
    "md": (".md", ".markdown"), "txt": (".txt",), "sh": (".sh", ".bash", ".zsh"), "yaml": (".yaml", ".yml"),
    "toml": (".toml",), "rust": (".rs",), "go": (".go",), "java": (".java",), "c": (".c", ".h"),
    "cpp": (".cpp", ".cc", ".hpp", ".hh", ".cxx"), "html": (".html", ".htm"), "css": (".css",),
}
SKIPPED_DIRS = {".git"}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "Bash",
        "description": (
            "Executes a bash command and returns its output. The working directory persists between calls; "
            "shell variables do not. The command runs with the session's environment. timeout is in "
            "milliseconds (default 120000, maximum 600000); a command past it is killed with its process "
            "group. Output longer than 30000 characters is truncated. Quote paths that contain spaces."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The command to execute"},
                "timeout": {"type": "number", "description": "Optional timeout in milliseconds (max 600000)"},
                "description": {
                    "type": "string",
                    "description": "Clear, concise description of what this command does in 5-10 words",
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
    {
        "name": "Read",
        "description": (
            "Reads a file from the local filesystem. file_path should be absolute. By default it reads up to "
            "2000 lines from the start; offset (the line to start from, counted from 1) and limit (the number "
            "of lines) read a part. Lines longer than 2000 characters are truncated. Results are returned with "
            "line numbers, cat -n style. Image files (PNG, JPEG, GIF, WebP) are shown to you as images. A "
            "directory cannot be read; use Bash with ls for that."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "The absolute path to the file to read"},
                "offset": {"type": "integer", "description": "The line number to start reading from"},
                "limit": {"type": "integer", "description": "The number of lines to read"},
            },
            "required": ["file_path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "Glob",
        "description": (
            "Fast file pattern matching. Supports glob patterns like \"**/*.js\" or \"src/**/*.ts\". Returns "
            "matching file paths sorted by modification time, newest first, at most 100."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "The glob pattern to match files against"},
                "path": {
                    "type": "string",
                    "description": "The directory to search in. Omit it to search the working directory.",
                },
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "Grep",
        "description": (
            "Searches file contents with a regular expression. Filter files with glob (e.g. \"*.js\") or type "
            "(e.g. \"py\"). output_mode: \"files_with_matches\" (default) lists the files, \"content\" shows the "
            "matching lines (with -A, -B, -C context and -n line numbers), \"count\" counts matches per file. "
            "Use multiline: true for patterns that span lines."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "The regular expression to search for"},
                "path": {"type": "string", "description": "File or directory to search in (default: the working directory)"},
                "glob": {"type": "string", "description": "Glob pattern to filter files (e.g. \"*.js\")"},
                "type": {"type": "string", "description": "File type to search (e.g. \"py\", \"js\")"},
                "output_mode": {
                    "type": "string",
                    "enum": ["content", "files_with_matches", "count"],
                    "description": "Output mode (default files_with_matches)",
                },
                "-i": {"type": "boolean", "description": "Case insensitive search"},
                "-n": {"type": "boolean", "description": "Show line numbers (content mode; default true)"},
                "-A": {"type": "number", "description": "Lines to show after each match (content mode)"},
                "-B": {"type": "number", "description": "Lines to show before each match (content mode)"},
                "-C": {"type": "number", "description": "Lines to show before and after each match (content mode)"},
                "head_limit": {"type": "number", "description": "Limit output to the first N lines or entries"},
                "multiline": {"type": "boolean", "description": "Let . match newlines and patterns span lines"},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
    {
        "name": "Write",
        "description": (
            "Writes a file to the local filesystem, overwriting an existing one. file_path should be absolute "
            "and inside the working directory. An existing file must be read with Read first. Prefer Edit for "
            "changes to an existing file."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "The absolute path to the file to write"},
                "content": {"type": "string", "description": "The content to write to the file"},
            },
            "required": ["file_path", "content"],
            "additionalProperties": False,
        },
    },
    {
        "name": "Edit",
        "description": (
            "Performs exact string replacement in a file inside the working directory. The file must be read "
            "with Read first. old_string must match the file exactly, including indentation, and must be "
            "unique in the file unless replace_all is true. An empty old_string on a missing file creates it."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "The absolute path to the file to modify"},
                "old_string": {"type": "string", "description": "The text to replace"},
                "new_string": {"type": "string", "description": "The text to replace it with"},
                "replace_all": {"type": "boolean", "description": "Replace all occurrences (default false)"},
            },
            "required": ["file_path", "old_string", "new_string"],
            "additionalProperties": False,
        },
    },
]

TOOL_NAMES = tuple(tool["name"] for tool in TOOL_DEFINITIONS)


@dataclasses.dataclass
class ToolResult:
    content: str | list[dict[str, Any]]
    is_error: bool = False


def _error(text: str) -> ToolResult:
    return ToolResult(content=text, is_error=True)


def _number(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _expand_braces(pattern: str) -> list[str]:
    """`a/{b,c}/*.py` as `a/b/*.py` and `a/c/*.py` (one level at a time)."""
    match = re.search(r"\{([^{}]*)\}", pattern)
    if match is None:
        return [pattern]
    head, tail = pattern[: match.start()], pattern[match.end():]
    out: list[str] = []
    for option in match.group(1).split(","):
        out.extend(_expand_braces(head + option + tail))
    return out


def _truncate_output(text: str, limit: int = BASH_MAX_OUTPUT) -> str:
    if len(text) <= limit:
        return text
    cut = text.rfind("\n", 0, limit)
    kept = text[:cut] if cut > 0 else text[:limit]
    rest = text[len(kept):].removeprefix("\n")
    left_out = rest.count("\n") + 1
    return f"{kept}\n\n... [{left_out} lines truncated] ..."


class Workspace:
    """The tools' state for one session: the run directory, the Bash working
    directory, what Read has seen (for the read-before-write rule) and the
    process a running Bash call holds (for a signal to kill)."""

    def __init__(self, root: Path, *, shell: str | None = None):
        self.root = Path(root).resolve()
        self.cwd = self.root
        self.shell = shell or default_shell()
        self.read_state: dict[str, int] = {}
        self.active: subprocess.Popen[bytes] | None = None
        self.runners: dict[str, Callable[[dict[str, Any]], ToolResult]] = {
            "Bash": self.bash, "Read": self.read, "Glob": self.glob, "Grep": self.grep,
            "Write": self.write, "Edit": self.edit,
        }

    # ---- shared --------------------------------------------------------------
    def run(self, name: str, tool_input: Any) -> ToolResult:
        runner = self.runners.get(name)
        if runner is None:
            return _error(f"No such tool available: {name}")
        if not isinstance(tool_input, dict):
            return _error(f"{name}: the input must be an object")
        try:
            return runner(tool_input)
        except Exception as error:  # a tool error is a result, never a crash
            return _error(f"{name} failed: {type(error).__name__}: {error}")

    def resolve(self, value: Any) -> Path:
        if not isinstance(value, str) or not value:
            raise ValueError("a path is required")
        path = Path(os.path.expanduser(value))
        return path if path.is_absolute() else self.root / path

    def inside(self, path: Path) -> bool:
        real = Path(os.path.realpath(path))
        return real == self.root or self.root in real.parents

    def kill_active(self) -> None:
        proc = self.active
        if proc is not None and proc.poll() is None:
            _kill_group(proc)

    # ---- Bash ----------------------------------------------------------------
    def bash(self, tool_input: dict[str, Any]) -> ToolResult:
        command = tool_input.get("command")
        if not isinstance(command, str) or not command.strip():
            return _error("Bash: command is required")
        requested = _number(tool_input.get("timeout"))
        timeout_ms = BASH_DEFAULT_TIMEOUT_MS if requested is None or requested <= 0 else min(requested, BASH_MAX_TIMEOUT_MS)
        if not self.cwd.is_dir():
            self.cwd = self.root
        handle, cwd_file = tempfile.mkstemp(prefix="assay-loop-cwd-")
        os.close(handle)
        script = f"{command}\n__assay_loop_status=$?\npwd -P > {_quote(cwd_file)}\nexit $__assay_loop_status\n"
        timed_out = False
        try:
            proc = subprocess.Popen(
                [self.shell, "-c", script], cwd=self.cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True,
            )
            self.active = proc
            try:
                out, err = proc.communicate(timeout=timeout_ms / 1000.0)
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_group(proc)
                out, err = _drain(proc)
            finally:
                self.active = None
            try:
                recorded = Path(cwd_file).read_text().strip()
                ended_in = Path(recorded) if recorded else None
                if ended_in is not None and ended_in.is_dir():
                    self.cwd = ended_in
            except OSError:
                pass
        finally:
            try:
                os.unlink(cwd_file)
            except OSError:
                pass
        stdout = out.decode("utf-8", errors="replace").rstrip("\n")
        stderr = err.decode("utf-8", errors="replace").rstrip("\n")
        reset = ""
        if not self.inside(self.cwd):
            self.cwd = self.root
            reset = f"Shell cwd was reset to {self.root}"
        if timed_out:
            parts = [f"Command timed out after {_duration(timeout_ms)}", stderr, stdout]
            return _error(_with_note(_truncate_output("\n".join(part for part in parts if part)), reset))
        code = proc.returncode
        if code != 0:
            parts = [f"Exit code {code}", stderr, stdout]
            return _error(_with_note(_truncate_output("\n".join(part for part in parts if part)), reset))
        text = "\n".join(part for part in (stdout, stderr) if part)
        return ToolResult(content=_with_note(_truncate_output(text) if text else "(no output)", reset))

    # ---- Read ----------------------------------------------------------------
    def read(self, tool_input: dict[str, Any]) -> ToolResult:
        path = self.resolve(tool_input.get("file_path"))
        if not path.exists():
            return _error(f"File does not exist: {path}")
        if path.is_dir():
            return _error(f"EISDIR: {path} is a directory, not a file; use Bash with ls to list it.")
        media = IMAGE_TYPES.get(path.suffix.lower())
        if media is not None:
            if path.stat().st_size > READ_MAX_IMAGE_BYTES:
                return _error(
                    f"Image file {path} is {path.stat().st_size} bytes, above the {READ_MAX_IMAGE_BYTES} bytes "
                    "an image may have here; make a smaller copy and read that."
                )
            data = path.read_bytes()
            self.read_state[str(path.resolve())] = path.stat().st_mtime_ns
            return ToolResult(content=[{
                "type": "image",
                "source": {"type": "base64", "media_type": media, "data": base64.standard_b64encode(data).decode("ascii")},
            }])
        raw = path.read_bytes()
        if b"\0" in raw[:8000]:
            return _error(f"{path} is a binary file and cannot be read as text.")
        text = raw.decode("utf-8", errors="replace")
        self.read_state[str(path.resolve())] = path.stat().st_mtime_ns
        lines = text.split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        if not lines:
            return ToolResult(content="<system-reminder>Warning: the file exists but the contents are empty.</system-reminder>")
        offset = _number(tool_input.get("offset"))
        limit = _number(tool_input.get("limit"))
        start = max(1, offset or 1)
        count = limit if limit is not None and limit > 0 else READ_DEFAULT_LINES
        if start > len(lines):
            return ToolResult(content=(
                f"<system-reminder>Warning: the file exists but is shorter than the provided offset ({start}). "
                f"The file has {len(lines)} lines.</system-reminder>"
            ))
        chosen = lines[start - 1:start - 1 + count]
        numbered = "\n".join(
            f"{number:>6}\t{line[:READ_MAX_LINE]}" for number, line in enumerate(chosen, start)
        )
        if len(numbered) > READ_MAX_CHARACTERS:
            return _error(
                f"File content ({len(numbered)} characters) exceeds the maximum allowed ({READ_MAX_CHARACTERS}). "
                "Use offset and limit to read part of the file, or Grep to search it."
            )
        return ToolResult(content=numbered)

    # ---- Glob ----------------------------------------------------------------
    def glob(self, tool_input: dict[str, Any]) -> ToolResult:
        pattern = tool_input.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            return _error("Glob: pattern is required")
        base = self.resolve(tool_input["path"]) if tool_input.get("path") else self.root
        if not base.is_dir():
            return _error(f"Directory does not exist: {base}")
        found: dict[str, float] = {}
        for expanded in _expand_braces(pattern):
            if Path(expanded).is_absolute():
                anchor, relative = Path(expanded).anchor, str(Path(expanded).relative_to(Path(expanded).anchor))
                matches = Path(anchor).glob(relative)
            else:
                matches = base.glob(expanded)
            for match in matches:
                if match.is_file() and not (SKIPPED_DIRS & set(match.parts)):
                    try:
                        found[str(match)] = match.stat().st_mtime
                    except OSError:
                        continue
        if not found:
            return ToolResult(content="No files found")
        ordered = sorted(found, key=lambda name: (-found[name], name))
        lines = ordered[:GLOB_MAX_RESULTS]
        if len(ordered) > GLOB_MAX_RESULTS:
            lines.append("(Results are truncated. Consider using a more specific path or pattern.)")
        return ToolResult(content="\n".join(lines))

    # ---- Grep ----------------------------------------------------------------
    def grep(self, tool_input: dict[str, Any]) -> ToolResult:
        pattern = tool_input.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            return _error("Grep: pattern is required")
        flags = re.IGNORECASE if tool_input.get("-i") else 0
        multiline = bool(tool_input.get("multiline"))
        if multiline:
            flags |= re.DOTALL | re.MULTILINE
        try:
            regex = re.compile(pattern, flags)
        except re.error as error:
            return _error(f"Grep: invalid regular expression: {error}")
        base = self.resolve(tool_input["path"]) if tool_input.get("path") else self.root
        if not base.exists():
            return _error(f"Path does not exist: {base}")
        mode = tool_input.get("output_mode") or "files_with_matches"
        if mode not in ("content", "files_with_matches", "count"):
            return _error(f"Grep: output_mode {mode!r} is not one of content, files_with_matches, count")
        files = self._grep_files(base, tool_input.get("glob"), tool_input.get("type"))
        context = _number(tool_input.get("-C")) or 0
        before = _number(tool_input.get("-B")) or context
        after = _number(tool_input.get("-A")) or context
        numbers = tool_input.get("-n", True) is not False
        single = base.is_file()
        head_limit = _number(tool_input.get("head_limit"))
        entries: list[str] = []
        matched: list[Path] = []
        for file in files:
            try:
                raw = file.read_bytes()
            except OSError:
                continue
            if b"\0" in raw[:8000]:
                continue
            text = raw.decode("utf-8", errors="replace")
            if multiline:
                hits = list(regex.finditer(text))
                if not hits:
                    continue
                matched.append(file)
                if mode == "count":
                    entries.append(f"{file}:{len(hits)}")
                elif mode == "content":
                    for hit in hits:
                        line_number = text.count("\n", 0, hit.start()) + 1
                        prefix = "" if single else f"{file}:"
                        prefix += f"{line_number}:" if numbers else ""
                        entries.append(f"{prefix}{hit.group(0)}")
                continue
            lines = text.splitlines()
            hit_lines = [index for index, line in enumerate(lines) if regex.search(line)]
            if not hit_lines:
                continue
            matched.append(file)
            if mode == "count":
                entries.append(f"{file}:{len(hit_lines)}")
            elif mode == "content":
                shown: set[int] = set()
                for index in hit_lines:
                    for neighbour in range(max(0, index - before), min(len(lines), index + after + 1)):
                        shown.add(neighbour)
                previous = None
                for index in sorted(shown):
                    if previous is not None and index > previous + 1:
                        entries.append("--")
                    separator = ":" if index in hit_lines else "-"
                    prefix = "" if single else f"{file}{separator}"
                    prefix += f"{index + 1}{separator}" if numbers else ""
                    entries.append(f"{prefix}{lines[index]}")
                    previous = index
        if mode == "files_with_matches":
            if not matched:
                return ToolResult(content="No files found")
            ordered = sorted(matched, key=lambda path: (-_mtime(path), str(path)))
            names = [str(path) for path in ordered]
            if head_limit is not None and head_limit > 0:
                names = names[:head_limit]
            return ToolResult(content=f"Found {len(matched)} file{'s' if len(matched) != 1 else ''}\n" + "\n".join(names))
        if not entries:
            return ToolResult(content="No matches found")
        if head_limit is not None and head_limit > 0:
            entries = entries[:head_limit]
        return ToolResult(content=_truncate_output("\n".join(entries)))

    def _grep_files(self, base: Path, glob: Any, kind: Any) -> list[Path]:
        if base.is_file():
            return [base]
        suffixes = GREP_TYPES.get(kind) if isinstance(kind, str) else None
        globs = _expand_braces(glob) if isinstance(glob, str) and glob else []
        out: list[Path] = []
        for directory, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(name for name in dirnames if name not in SKIPPED_DIRS)
            for name in sorted(filenames):
                path = Path(directory) / name
                if suffixes is not None and path.suffix not in suffixes:
                    continue
                if globs:
                    relative = str(path.relative_to(base))
                    if not any(fnmatch.fnmatch(name, item) or fnmatch.fnmatch(relative, item) for item in globs):
                        continue
                out.append(path)
        return out

    # ---- Write and Edit ----------------------------------------------------------
    def _writable(self, path: Path) -> ToolResult | None:
        if not self.inside(path):
            return _error(
                f"Permission denied: {path} is outside the working directory {self.root}; "
                "Write and Edit may only change files inside it."
            )
        if path.exists() and path.is_dir():
            return _error(f"EISDIR: {path} is a directory")
        if path.exists():
            seen = self.read_state.get(str(path.resolve()))
            if seen is None:
                return _error("File has not been read yet. Read it first before writing to it.")
            if path.stat().st_mtime_ns != seen:
                return _error(
                    "File has been modified since read, either by the user or by a linter. "
                    "Read it again before attempting to write it."
                )
        return None

    def _wrote(self, path: Path) -> None:
        self.read_state[str(path.resolve())] = path.stat().st_mtime_ns

    def write(self, tool_input: dict[str, Any]) -> ToolResult:
        path = self.resolve(tool_input.get("file_path"))
        content = tool_input.get("content")
        if not isinstance(content, str):
            return _error("Write: content must be a string")
        refusal = self._writable(path)
        if refusal is not None:
            return refusal
        existed = path.exists()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        self._wrote(path)
        if existed:
            return ToolResult(content=f"The file {path} has been updated successfully.")
        return ToolResult(content=f"File created successfully at: {path}")

    def edit(self, tool_input: dict[str, Any]) -> ToolResult:
        path = self.resolve(tool_input.get("file_path"))
        old = tool_input.get("old_string")
        new = tool_input.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str):
            return _error("Edit: old_string and new_string must be strings")
        if old == new:
            return _error("No changes to make: old_string and new_string are exactly the same.")
        if not self.inside(path):
            return self._writable(path) or _error("Permission denied")
        if not path.exists():
            if old == "":
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(new, encoding="utf-8")
                self._wrote(path)
                return ToolResult(content=f"File created successfully at: {path}")
            return _error(f"File does not exist: {path}")
        refusal = self._writable(path)
        if refusal is not None:
            return refusal
        text = path.read_text(encoding="utf-8", errors="replace")
        if old == "":
            return _error("Cannot create new file - file already exists.")
        found = text.count(old)
        if found == 0:
            return _error(f"String to replace not found in file.\nString: {old}")
        if found > 1 and not tool_input.get("replace_all"):
            return _error(
                f"Found {found} matches of the string to replace, but replace_all is false. To replace all "
                "occurrences, set replace_all to true. To replace only one occurrence, please provide more "
                f"context to uniquely identify the instance.\nString: {old}"
            )
        updated = text.replace(old, new) if tool_input.get("replace_all") else text.replace(old, new, 1)
        path.write_text(updated, encoding="utf-8")
        self._wrote(path)
        return ToolResult(content=f"The file {path} has been updated successfully.")


def default_shell() -> str:
    shell = os.environ.get("SHELL", "")
    if Path(shell).name in ("bash", "zsh") and os.access(shell, os.X_OK):
        return shell
    for candidate in ("/bin/bash", "/usr/bin/bash", "/bin/sh"):
        if os.access(candidate, os.X_OK):
            return candidate
    return "sh"


def _quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _duration(milliseconds: int) -> str:
    seconds = milliseconds / 1000.0
    if seconds < 60:
        return f"{seconds:g}s"
    minutes, rest = divmod(int(seconds), 60)
    return f"{minutes}m {rest}s"


def _with_note(text: str, note: str) -> str:
    return f"{text}\n{note}" if note else text


def _drain(proc: subprocess.Popen[bytes]) -> tuple[bytes, bytes]:
    """The output of a killed command, without waiting on pipes a process
    outside its group may still hold open."""
    try:
        return proc.communicate(timeout=DRAIN_SECONDS)
    except subprocess.TimeoutExpired:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        proc.wait()
        return b"", b""


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _kill_group(proc: subprocess.Popen[bytes]) -> None:
    """SIGTERM to the process group, SIGKILL after a grace period."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    while time.monotonic() < deadline and proc.poll() is None:
        time.sleep(0.05)
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
