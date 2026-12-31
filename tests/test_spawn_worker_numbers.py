"""The CPU time a profile reports for multiprocessing "spawn" workers matches
what the program measures itself. Runs on Windows too, where spawn is the
default and children are started differently."""

import json
import pathlib
import subprocess
import sys
from typing import Any, Dict

PROGRAM = """\
import hashlib, json, multiprocessing as mp, time

DATA = bytes(4_000_000)

def slow(seconds):
    start = time.process_time()
    while time.process_time() - start < seconds:
        sum(i * i for i in range(20000))  # SLOW
    return time.process_time() - start

def quick(seconds):
    start = time.process_time()
    while time.process_time() - start < seconds:
        sum(i * i for i in range(20000))  # QUICK
    return time.process_time() - start

def native(seconds):
    start = time.process_time()
    while time.process_time() - start < seconds:
        hashlib.sha256(DATA).digest()  # NATIVE
    return time.process_time() - start

def parent(seconds):
    start = time.process_time()
    while time.process_time() - start < seconds:
        sum(i * i for i in range(20000))  # PARENT
    return time.process_time() - start

def worker(_):
    return slow(1.2), quick(0.4), native(0.8)

if __name__ == "__main__":
    with mp.get_context("spawn").Pool(2) as p:
        times = p.map(worker, range(4), chunksize=1)
    slow_s, quick_s, native_s = map(sum, zip(*times))
    truth = dict(SLOW=slow_s, QUICK=quick_s, NATIVE=native_s, PARENT=parent(1.6))
    with open("truth.json", "w") as f:
        json.dump(truth, f)
"""


def test_spawn_worker_cpu_times_match_the_program(tmp_path: pathlib.Path) -> None:
    (tmp_path / "program.py").write_text(PROGRAM)
    # Files, not pipes: a child that outlives the program would hold them open.
    with open(tmp_path / "log.txt", "w") as log:
        proc = subprocess.run(
            [sys.executable, "-m", "scalene", "run", "--cpu-only", "program.py"],
            cwd=tmp_path,
            stdout=log,
            stderr=log,
            timeout=120,
        )
    output = (tmp_path / "log.txt").read_text()
    assert proc.returncode == 0, output
    assert "Traceback" not in output, output

    truth: Dict[str, float] = json.loads((tmp_path / "truth.json").read_text())
    profile: Dict[str, Any] = json.loads(
        (tmp_path / "scalene-profile.json").read_text()
    )
    python = dict.fromkeys(truth, 0.0)
    total = dict.fromkeys(truth, 0.0)
    for name, contents in profile["files"].items():
        if not name.endswith("program.py"):
            continue
        for line in contents["lines"]:
            for marker in truth:
                if f"# {marker}" in line["line"]:
                    python[marker] = line["n_cpu_percent_python"]
                    total[marker] = python[marker] + line["n_cpu_percent_c"]

    expected = {m: 100 * t / sum(truth.values()) for m, t in truth.items()}
    report = f"\nprofile: {total}\nPython part: {python}\nexpected: {expected}"
    print(report)
    # The rest is mostly the parent waiting for the workers to start and run.
    assert sum(total.values()) > 30, report
    for marker in truth:
        share = 100 * total[marker] / sum(total.values())
        assert abs(share - expected[marker]) < 10, marker + report
    assert python["SLOW"] > 0.7 * total["SLOW"], report
    assert python["NATIVE"] < 0.3 * total["NATIVE"], report
