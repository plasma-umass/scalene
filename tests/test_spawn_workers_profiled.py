"""multiprocessing workers started with "spawn" are profiled, and a child
process with nothing to report leaves its parent's profile alone."""

import json
import os
import pathlib
import signal
import subprocess
import sys
import textwrap
import types
from typing import Any, Dict

import pytest

from scalene import scalene_utility

PRELUDE = """\
import hashlib, multiprocessing as mp, os, subprocess, sys, time

def burn(seconds):
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        sum(i * i for i in range(2000))  # BURN

def work(i):
    burn(1)
    return i

def allocate(i):
    keep = [bytearray(12_000_000) for _ in range(10)]  # ALLOCATE
    burn(0.3)
    return len(keep)

def echo(item):
    i, data = item
    burn(0.004)
    return i, data

"""


def profile(tmp_path: pathlib.Path, main: str, *options: str) -> Dict[str, Any]:
    program = tmp_path / "program.py"
    program.write_text(
        PRELUDE + 'if __name__ == "__main__":\n' + textwrap.indent(main, "    ")
    )
    # No -o: a child doesn't know the parent's, and would write to the default.
    out = tmp_path / "scalene-profile.json"
    proc = subprocess.run(
        [sys.executable, "-m", "scalene", "run", *options, str(program)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    assert "Traceback" not in proc.stderr, proc.stderr
    # Children that outlive the program have finished by now, too: they hold
    # the output pipes, which run() reads to the end.
    result = json.loads(out.read_text())
    assert result, "the profile is empty"
    return result


def line(result: Dict[str, Any], marker: str) -> Dict[str, Any]:
    lines = [
        entry
        for name, f in result["files"].items()
        if name.endswith("program.py")
        for entry in f["lines"]
        if f"# {marker}" in entry["line"]
    ]
    assert len(lines) == 1, f"{marker} line not in the profile"
    return lines[0]


@pytest.mark.parametrize(
    "main",
    [
        # Leaving the `with` block terminates the workers.
        'with mp.get_context("spawn").Pool(2) as p: p.map(work, range(2))',
        'p = mp.get_context("spawn").Pool(2); p.map(work, range(2)); p.close(); p.join()',
        'ps = [mp.get_context("spawn").Process(target=work, args=(i,)) for i in range(2)]\n'
        "for p in ps: p.start()\n"
        "for p in ps: p.join()",
        "from concurrent.futures import ProcessPoolExecutor as E\n"
        'with E(2, mp_context=mp.get_context("spawn")) as e: list(e.map(work, range(2)))',
    ],
    ids=["pool-with", "pool-close", "process", "executor"],
)
def test_spawn_workers_cpu_time(tmp_path: pathlib.Path, main: str) -> None:
    burn = line(profile(tmp_path, main, "--cpu-only"), "BURN")
    # The rest is mostly the parent waiting for the workers to start and run.
    assert burn["n_cpu_percent_python"] + burn["n_cpu_percent_c"] > 30


def test_spawn_workers_memory(tmp_path: pathlib.Path) -> None:
    main = 'with mp.get_context("spawn").Pool(2) as p: p.map(allocate, range(2))'
    # Two workers allocate 120 MB each.
    assert line(profile(tmp_path, main, "--memory"), "ALLOCATE")["n_malloc_mb"] > 150


def test_spawn_workers_transfer_data_intact(tmp_path: pathlib.Path) -> None:
    main = """\
items = [os.urandom(n) for n in (10, 4_000, 70_000, 300_000, 2_000_000)] * 40
with mp.get_context("spawn").Pool(4) as p:
    for i, data in p.imap_unordered(echo, enumerate(items)):
        assert data == items[i]
"""
    profile(tmp_path, main, "--cpu-only", "--cpu-sampling-rate", "0.002")


def test_child_without_samples_does_not_overwrite_profile(
    tmp_path: pathlib.Path,
) -> None:
    """A child that only sleeps uses no CPU time, and finishes last."""
    main = """\
subprocess.Popen([sys.executable, "-c", "import time; time.sleep(3)"])
burn(1)
"""
    line(profile(tmp_path, main, "--cpu-only", "--use-virtual-time"), "BURN")


@pytest.mark.skipif(sys.platform == "win32", reason="Scalene wraps os on Unix only")
def test_patched_functions_work_after_globals_are_cleared(monkeypatch) -> None:
    """At exit, Python can clear a module's globals before the last calls to
    the os functions Scalene wraps (3.13t closing a worker's pipes)."""
    module = types.ModuleType("fake_os")
    module.getpid = os.getpid
    scalene_utility.patch_module_functions_with_signal_blocking(module, signal.SIGALRM)
    monkeypatch.setattr(scalene_utility, "signal", None)
    monkeypatch.setattr(scalene_utility, "os", None)
    assert module.getpid() == os.getpid()


def test_subprocess_is_profiled(tmp_path: pathlib.Path) -> None:
    """A child Python's time is merged into the profile."""
    main = 'subprocess.run([sys.executable, "-c", "import program; program.work(0)"])'
    burn = line(profile(tmp_path, main, "--cpu-only"), "BURN")
    assert burn["n_cpu_percent_python"] + burn["n_cpu_percent_c"] > 30


def test_terminated_worker_keeps_its_profile(tmp_path: pathlib.Path) -> None:
    main = """\
p = mp.get_context("spawn").Process(target=burn, args=(60,))
p.start()
time.sleep(4)
start = time.perf_counter()
p.terminate()
p.join()
assert p.exitcode == -15, p.exitcode
assert time.perf_counter() - start < 4
"""
    burn = line(profile(tmp_path, main, "--cpu-only"), "BURN")
    assert burn["n_cpu_percent_python"] + burn["n_cpu_percent_c"] > 20
