"""`scalene run` must exit the way the profiled program would.

`sys.exit()`, `sys.exit(None)` and `sys.exit(main())` with a `main()` that
returns nothing all mean success, but Scalene exited with status 1 for them.
For `sys.exit("message")`, it dropped the message.
"""

import subprocess
import sys
import textwrap

import pytest


def _run(tmp_path, code):
    program = tmp_path / "program.py"
    program.write_text(textwrap.dedent(code), encoding="utf-8")
    cmd = [sys.executable, "-m", "scalene", "run", "--cpu-only"]
    cmd += ["-o", str(tmp_path / "profile.json"), str(program)]
    return subprocess.run(
        cmd, cwd=tmp_path, capture_output=True, text=True, timeout=120
    )


@pytest.mark.parametrize(
    ("statement", "status"),
    [
        ("pass", 0),
        ("sys.exit()", 0),
        ("sys.exit(None)", 0),
        ("raise SystemExit", 0),
        ("sys.exit(0)", 0),
        ("sys.exit(3)", 3),
        ("sys.exit('no such account')", 1),
    ],
)
def test_exit_status_matches_python(tmp_path, statement, status) -> None:
    result = _run(tmp_path, f"import sys\n{statement}\n")
    assert result.returncode == status, result.stderr
    assert ("no such account" in result.stderr) == ("no such account" in statement)


def test_child_process_exit_status(tmp_path) -> None:
    """Python children run under Scalene too, so they had the same problem."""
    result = _run(
        tmp_path,
        """
        import subprocess, sys

        for code in ("sys.exit()", "sys.exit(4)", "sys.exit('child failed')"):
            child = subprocess.run(
                [sys.executable, "-c", f"import sys; {code}"],
                stderr=subprocess.PIPE,
                universal_newlines=True,
            )
            print(child.returncode, "child failed" in child.stderr)
        """,
    )
    assert result.returncode == 0, result.stderr
    lines = [line for line in result.stdout.splitlines() if line[:1].isdigit()]
    assert lines == ["0 False", "4 False", "1 True"]
