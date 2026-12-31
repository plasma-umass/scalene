"""`scalene run` runs the program it is given, not a '.py' file among its arguments."""

import subprocess
import sys

import pytest


@pytest.fixture
def scripts(tmp_path):
    for name in ("tool", "prog.py", "input.py"):
        (tmp_path / name).write_text(
            f"import sys\nprint('ran {name} with', sys.argv[1:])\n"
        )
    return tmp_path


def run(cwd, *args):
    result = subprocess.run(
        [sys.executable, "-m", "scalene", "run", "--cpu-only", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return [line for line in result.stdout.splitlines() if line.startswith("ran ")]


def test_script_without_suffix_gets_py_file_as_argument(scripts):
    assert run(scripts, "tool", "input.py") == ["ran tool with ['input.py']"]


def test_script_without_suffix_after_interpreter_flag(scripts):
    assert run(scripts, "-B", str(scripts / "tool"), "input.py") == [
        "ran tool with ['input.py']"
    ]


def test_first_py_file_is_the_program(scripts):
    assert run(scripts, "prog.py", "input.py") == ["ran prog.py with ['input.py']"]


@pytest.mark.parametrize("interpreter", ["python", sys.executable])
def test_interpreter_before_the_program_is_skipped(scripts, interpreter):
    assert run(scripts, interpreter, "prog.py") == ["ran prog.py with ['prog.py']"]


@pytest.mark.parametrize("name", ["python", "python3", "python3.14t", "python.bat"])
def test_interpreter_that_is_a_script_is_skipped(scripts, name):
    shim = scripts / name
    shim.write_text('#!/bin/sh\nexec pyenv exec "$(basename "$0")" "$@"\n')
    assert run(scripts, str(shim), "prog.py") == ["ran prog.py with ['prog.py']"]
