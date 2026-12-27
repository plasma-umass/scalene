"""Scalene's own `from __future__ import annotations` must not apply to the program.

`compile()` passes on the `__future__` features of the file that calls it, so the
annotations of a profiled program were strings instead of types.
"""

import subprocess
import sys
import textwrap


def _run(tmp_path, code):
    program = tmp_path / "program.py"
    program.write_text(textwrap.dedent(code), encoding="utf-8")
    cmd = [sys.executable, "-m", "scalene", "run", "--cpu-only"]
    cmd += ["-o", str(tmp_path / "profile.json"), str(program)]
    return subprocess.run(
        cmd, cwd=tmp_path, capture_output=True, text=True, timeout=120
    )


def test_annotations_are_types(tmp_path) -> None:
    result = _run(
        tmp_path,
        """
        import argparse
        from dataclasses import dataclass, fields

        @dataclass
        class Config:
            batch_size: int = 32

        parser = argparse.ArgumentParser()
        for field in fields(Config):
            parser.add_argument(f"--{field.name}", type=field.type)
        print(parser.parse_args(["--batch_size", "64"]))
        """,
    )
    assert "Namespace(batch_size=64)" in result.stdout, result.stderr


def test_program_can_ask_for_string_annotations(tmp_path) -> None:
    result = _run(
        tmp_path,
        """
        from __future__ import annotations

        def f(x: int): ...

        print("annotations:", f.__annotations__)
        """,
    )
    assert "annotations: {'x': 'int'}" in result.stdout, result.stderr


def test_annotations_in_child_process(tmp_path) -> None:
    """Python children run under Scalene too; their `-c` code is compiled elsewhere."""
    result = _run(
        tmp_path,
        """
        import subprocess, sys

        code = "def f(x: int): ...\\nprint('annotations:', f.__annotations__)"
        subprocess.run([sys.executable, "-c", code])
        """,
    )
    assert "annotations: {'x': <class 'int'>}" in result.stdout, result.stderr
