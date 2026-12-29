"""A process that SIGTERM ends must look that way to its parent.

Scalene handles SIGTERM to save the profile. It then exited with status 143,
so `Process.terminate()` gave an exitcode of 143 instead of -SIGTERM.
"""

import json
import signal
import subprocess
import sys
import textwrap

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Windows has no SIGTERM delivery"
)


def _run(tmp_path, code, *options):
    program = tmp_path / "program.py"
    program.write_text(textwrap.dedent(code), encoding="utf-8")
    cmd = [sys.executable, "-m", "scalene", "run", *options]
    cmd += ["-o", str(tmp_path / "profile.json"), str(program)]
    return subprocess.run(
        cmd, cwd=tmp_path, capture_output=True, text=True, timeout=120
    )


@pytest.mark.parametrize("method", ["fork", "spawn"])
def test_terminated_process_exitcode(tmp_path, method) -> None:
    result = _run(
        tmp_path,
        f"""
        import multiprocessing
        import time

        def child(ready):
            ready.set()
            time.sleep(60)

        if __name__ == "__main__":
            ctx = multiprocessing.get_context("{method}")
            ready = ctx.Event()
            p = ctx.Process(target=child, args=(ready,))
            p.start()
            ready.wait()
            p.terminate()
            p.join()
            print("exitcode", p.exitcode)
        """,
        "--cpu-only",
    )
    assert result.returncode == 0, result.stderr
    assert f"exitcode {-signal.SIGTERM}" in result.stdout, result.stderr


def test_terminated_subprocess_returncode(tmp_path) -> None:
    result = _run(
        tmp_path,
        """
        import subprocess, sys

        code = "import time; print('ready', flush=True); time.sleep(60)"
        p = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        p.stdout.readline()
        p.terminate()
        print("returncode", p.wait())
        """,
        "--cpu-only",
    )
    assert result.returncode == 0, result.stderr
    assert f"returncode {-signal.SIGTERM}" in result.stdout, result.stderr


@pytest.mark.parametrize("option", ["--cpu-only", "--memory"])
def test_terminated_program(tmp_path, option) -> None:
    """The program's status gets through the relaunch, and its profile is saved."""
    result = _run(
        tmp_path,
        """
        import os, signal, time

        end = time.perf_counter() + 2
        while time.perf_counter() < end:
            sum(range(1000))
        os.kill(os.getpid(), signal.SIGTERM)
        time.sleep(60)
        """,
        option,
    )
    assert result.returncode == -signal.SIGTERM, result.stderr
    profile = json.loads((tmp_path / "profile.json").read_text())
    files = profile.get("files", {})
    assert any(f.endswith("program.py") for f in files), (profile, result.stderr)
