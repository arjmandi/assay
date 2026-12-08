"""The player loop's six tools (src/assay_loop/tools.py): Claude Code's names
and input fields, the happy and the error path of each, Bash's working
directory, timeout, process-group kill and output cap, Read's numbered lines
and image block, the confinement of Write and Edit to the run directory, and
a tool error as a result, never an exception. No model, no network."""

from __future__ import annotations

import base64
import os
import struct
import time
import zlib
from pathlib import Path

from assay_loop import tools
from assay_loop.tools import Workspace


def _png(path: Path) -> bytes:
    """A 1x1 PNG, written by hand (no pillow needed)."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    data = (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b"")
    )
    path.write_bytes(data)
    return data


def _workspace(tmp_path: Path) -> Workspace:
    root = tmp_path / "run"
    root.mkdir()
    return Workspace(root, shell="/bin/sh")


def test_tool_names_and_input_fields_are_claude_codes():
    by_name = {tool["name"]: tool["input_schema"] for tool in tools.TOOL_DEFINITIONS}
    assert list(by_name) == ["Bash", "Read", "Glob", "Grep", "Write", "Edit"]
    assert list(by_name["Bash"]["properties"]) == ["command", "timeout", "description"]
    assert list(by_name["Read"]["properties"]) == ["file_path", "offset", "limit"]
    assert by_name["Read"]["properties"]["offset"]["type"] == "integer"
    assert list(by_name["Glob"]["properties"]) == ["pattern", "path"]
    assert {"pattern", "path", "glob", "type", "output_mode", "-i", "-n", "-A", "-B", "-C", "head_limit", "multiline"} == set(by_name["Grep"]["properties"])
    assert list(by_name["Write"]["properties"]) == ["file_path", "content"]
    assert list(by_name["Edit"]["properties"]) == ["file_path", "old_string", "new_string", "replace_all"]
    assert {name: schema["required"] for name, schema in by_name.items()} == {
        "Bash": ["command"], "Read": ["file_path"], "Glob": ["pattern"], "Grep": ["pattern"],
        "Write": ["file_path", "content"], "Edit": ["file_path", "old_string", "new_string"],
    }


def test_bash_runs_in_the_run_directory_with_the_inherited_environment(tmp_path, monkeypatch):
    space = _workspace(tmp_path)
    monkeypatch.setenv("ASSAY", "/x/bin/assay")
    result = space.run("Bash", {"command": "pwd; echo \"$ASSAY\"", "description": "where"})
    assert not result.is_error
    assert result.content == f"{space.root}\n/x/bin/assay"


def test_bash_keeps_its_working_directory_between_calls_and_not_its_variables(tmp_path):
    space = _workspace(tmp_path)
    (space.root / "sub").mkdir()
    assert space.run("Bash", {"command": "cd sub && X=1"}).content == "(no output)"
    assert space.run("Bash", {"command": "pwd; echo \"[$X]\""}).content == f"{space.root / 'sub'}\n[]"


def test_bash_leaving_the_run_directory_is_moved_back(tmp_path):
    space = _workspace(tmp_path)
    result = space.run("Bash", {"command": f"cd {tmp_path} && echo out"})
    assert result.content == f"out\nShell cwd was reset to {space.root}"
    assert space.run("Bash", {"command": "pwd"}).content == str(space.root)


def test_bash_reports_a_nonzero_exit_as_an_error_with_both_streams(tmp_path):
    space = _workspace(tmp_path)
    result = space.run("Bash", {"command": "echo out; echo err >&2; exit 3"})
    assert result.is_error and result.content == "Exit code 3\nerr\nout"


def test_bash_timeout_kills_the_whole_process_group(tmp_path):
    space = _workspace(tmp_path)
    marker = tmp_path / "child.pid"
    started = time.monotonic()
    result = space.run("Bash", {"command": f"sleep 30 & echo $! > {marker}; sleep 30", "timeout": 500})
    assert time.monotonic() - started < 15
    assert result.is_error and result.content.startswith("Command timed out after 0.5s")
    child = int(marker.read_text())
    deadline = time.monotonic() + 5
    alive = True
    while time.monotonic() < deadline and alive:
        try:
            os.kill(child, 0)
            time.sleep(0.1)
        except ProcessLookupError:
            alive = False
    assert not alive, "the background child outlived the timeout"


def test_bash_timeout_default_and_maximum(tmp_path, monkeypatch):
    space = _workspace(tmp_path)
    seen: list[float] = []

    class Proc:
        returncode = 0

        def __init__(self, *args, **kwargs):
            pass

        def communicate(self, timeout=None):
            seen.append(timeout)
            return b"", b""

        def poll(self):
            return 0

    monkeypatch.setattr(tools.subprocess, "Popen", Proc)
    space.run("Bash", {"command": "true"})
    space.run("Bash", {"command": "true", "timeout": 10_000_000})
    space.run("Bash", {"command": "true", "timeout": 2_000})
    assert seen == [120.0, 600.0, 2.0]


def test_bash_output_is_capped_at_30000_characters_with_a_notice(tmp_path):
    space = _workspace(tmp_path)
    result = space.run("Bash", {"command": "seq 1 20000"})
    text = result.content
    assert isinstance(text, str) and not result.is_error
    kept, notice = text.split("\n\n... [")
    assert len(kept) <= 30_000 and kept.startswith("1\n2\n")
    assert notice.endswith(" lines truncated] ...")
    left_out = int(notice.split(" ")[0])
    assert left_out == 20000 - len(kept.split("\n"))


def test_bash_needs_a_command(tmp_path):
    result = _workspace(tmp_path).run("Bash", {"description": "nothing"})
    assert result.is_error and result.content == "Bash: command is required"


def test_read_numbers_lines_cat_n_style_with_offset_and_limit(tmp_path):
    space = _workspace(tmp_path)
    path = space.root / "notes.txt"
    path.write_text("".join(f"line {n}\n" for n in range(1, 3001)))
    whole = space.run("Read", {"file_path": str(path)}).content
    assert isinstance(whole, str)
    lines = whole.split("\n")
    assert len(lines) == 2000 and lines[0] == "     1\tline 1" and lines[-1] == "  2000\tline 2000"
    part = space.run("Read", {"file_path": "notes.txt", "offset": 2999, "limit": 5}).content
    assert part == "  2999\tline 2999\n  3000\tline 3000"


def test_read_errors_are_results(tmp_path):
    space = _workspace(tmp_path)
    missing = space.run("Read", {"file_path": str(space.root / "absent.txt")})
    assert missing.is_error and missing.content == f"File does not exist: {space.root / 'absent.txt'}"
    directory = space.run("Read", {"file_path": str(space.root)})
    assert directory.is_error and str(directory.content).startswith("EISDIR")
    nothing = space.run("Read", {})
    assert nothing.is_error and nothing.content == "Read failed: ValueError: a path is required"
    assert space.run("Read", "not an object").content == "Read: the input must be an object"
    assert space.run("Fly", {}).content == "No such tool available: Fly"


def test_read_of_a_png_is_an_image_block(tmp_path):
    space = _workspace(tmp_path)
    data = _png(space.root / "board.png")
    result = space.run("Read", {"file_path": str(space.root / "board.png")})
    assert not result.is_error
    assert result.content == [{
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": base64.standard_b64encode(data).decode("ascii")},
    }]


def test_glob_and_grep(tmp_path):
    space = _workspace(tmp_path)
    (space.root / "a").mkdir()
    (space.root / "a" / "one.py").write_text("alpha\nbeta\n")
    (space.root / "two.md").write_text("Beta gamma\n")
    found = space.run("Glob", {"pattern": "**/*.py"}).content
    assert found == str(space.root / "a" / "one.py")
    assert space.run("Glob", {"pattern": "*.rs"}).content == "No files found"
    assert space.run("Glob", {"pattern": "*", "path": "nowhere"}).is_error
    listed = space.run("Grep", {"pattern": "beta", "-i": True}).content
    assert isinstance(listed, str) and listed.startswith("Found 2 files\n")
    content = space.run("Grep", {"pattern": "beta", "output_mode": "content", "glob": "*.py"}).content
    assert content == f"{space.root / 'a' / 'one.py'}:2:beta"
    counted = space.run("Grep", {"pattern": "a", "output_mode": "count", "path": "two.md"}).content
    assert counted == f"{space.root / 'two.md'}:1"
    bad = space.run("Grep", {"pattern": "("})
    assert bad.is_error and str(bad.content).startswith("Grep: invalid regular expression")


def test_write_creates_and_needs_a_read_before_overwriting(tmp_path):
    space = _workspace(tmp_path)
    target = space.root / "deep" / "new.txt"
    created = space.run("Write", {"file_path": str(target), "content": "one\n"})
    assert created.content == f"File created successfully at: {target}" and target.read_text() == "one\n"
    existing = space.root / "old.txt"
    existing.write_text("before\n")
    refused = space.run("Write", {"file_path": str(existing), "content": "after\n"})
    assert refused.is_error and refused.content == "File has not been read yet. Read it first before writing to it."
    space.run("Read", {"file_path": str(existing)})
    assert space.run("Write", {"file_path": str(existing), "content": "after\n"}).content == f"The file {existing} has been updated successfully."
    assert existing.read_text() == "after\n"


def test_write_and_edit_refuse_paths_outside_the_run_directory(tmp_path):
    space = _workspace(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep\n")
    escape = space.root / "link"
    escape.symlink_to(tmp_path)
    for name, payload in (
        ("Write", {"file_path": str(outside), "content": "x"}),
        ("Write", {"file_path": "../outside.txt", "content": "x"}),
        ("Write", {"file_path": str(escape / "outside.txt"), "content": "x"}),
        ("Edit", {"file_path": str(outside), "old_string": "keep", "new_string": "x"}),
        ("Edit", {"file_path": str(escape / "fresh.txt"), "old_string": "", "new_string": "x"}),
    ):
        space.run("Read", {"file_path": str(outside)})
        result = space.run(name, payload)
        assert result.is_error, (name, payload)
        assert str(result.content).startswith("Permission denied: "), result.content
        assert "is outside the working directory" in str(result.content)
    assert outside.read_text() == "keep\n" and not (tmp_path / "fresh.txt").exists()


def test_edit_needs_a_unique_old_string_unless_replace_all(tmp_path):
    space = _workspace(tmp_path)
    path = space.root / "f.txt"
    path.write_text("a b a\n")
    space.run("Read", {"file_path": str(path)})
    twice = space.run("Edit", {"file_path": str(path), "old_string": "a", "new_string": "c"})
    assert twice.is_error and str(twice.content).startswith("Found 2 matches of the string to replace, but replace_all is false.")
    absent = space.run("Edit", {"file_path": str(path), "old_string": "z", "new_string": "c"})
    assert absent.is_error and str(absent.content).startswith("String to replace not found in file.")
    same = space.run("Edit", {"file_path": str(path), "old_string": "a", "new_string": "a"})
    assert same.is_error
    once = space.run("Edit", {"file_path": str(path), "old_string": "b", "new_string": "B"})
    assert once.content == f"The file {path} has been updated successfully." and path.read_text() == "a B a\n"
    every = space.run("Edit", {"file_path": str(path), "old_string": "a", "new_string": "c", "replace_all": True})
    assert not every.is_error and path.read_text() == "c B c\n"


def test_a_tool_that_raises_is_an_error_result(tmp_path, monkeypatch):
    space = _workspace(tmp_path)

    def broken(_input):
        raise RuntimeError("boom")

    space.runners["Glob"] = broken
    result = space.run("Glob", {"pattern": "*"})
    assert result.is_error and result.content == "Glob failed: RuntimeError: boom"
