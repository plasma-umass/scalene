"""Windows updates a process's CPU time only every 15.6 ms, while samples are
~10 ms apart. Shares must still come out right."""

import json
import math
import random
import subprocess
import sys

import pytest

from scalene.scalene_cpu_profiler import CoarseCPUClock

TICK = 1 / 64


def _samples(wall_times, cores=1.0):
    """(CPU time, wall time) per sample, for a process that keeps `cores`
    cores busy, as read from a clock that advances once per tick."""
    now = 0.3 * TICK
    shown = 0.0
    for wall in wall_times:
        now += wall
        ticks = math.floor(now / TICK) * TICK * cores
        yield ticks - shown, wall
        shown = ticks


def _random_intervals(n):
    rng = random.Random(0)
    return [rng.expovariate(100) + 0.0005 for _ in range(n)]


def test_busy_process_uses_all_its_wall_time():
    clock = CoarseCPUClock(TICK)
    for cpu, wall in _samples(_random_intervals(2000)):
        assert clock.user_time(cpu, wall) == pytest.approx(wall)


def test_idle_process_uses_no_time():
    clock = CoarseCPUClock(TICK)
    used = sum(clock.user_time(0.0, 0.01) for _ in range(1000))
    assert used <= TICK + 1e-9


@pytest.mark.parametrize("cores", [1.0, 2.0, 4.0])
def test_charged_time_follows_the_clock(cores):
    clock = CoarseCPUClock(TICK)
    intervals = _random_intervals(5000)
    charged = sum(
        clock.cpu_time(cpu, wall) for cpu, wall in _samples(intervals, cores)
    )
    assert charged == pytest.approx(cores * sum(intervals), rel=0.03)


def test_sample_is_charged_at_least_its_interval():
    clock = CoarseCPUClock(TICK)
    assert all(clock.cpu_time(0.0, 0.01) == 0.01 for _ in range(100))


def test_exact_clock_is_left_alone():
    clock = CoarseCPUClock(0.0)
    assert clock.user_time(0.02, 0.01) == 0.02
    assert clock.user_time(0.0, 0.01) == 0.0
    assert clock.cpu_time(0.03, 0.01) == 0.03
    assert clock.cpu_time(0.0, 0.01) == 0.01


def test_pure_python_loop_is_not_system_time(tmp_path):
    prog = tmp_path / "prog.py"
    prog.write_text(
        "import time\n"
        "end = time.perf_counter() + 2\n"
        "x = 0\n"
        "while time.perf_counter() < end:\n"
        "    for i in range(1000):\n"
        "        x += i * i\n"
    )
    out = tmp_path / "out.json"
    subprocess.run(
        [sys.executable, "-m", "scalene", "run", "--cpu-only", "-o", str(out), str(prog)],
        cwd=tmp_path,
        check=True,
        timeout=120,
    )
    files = json.loads(out.read_text())["files"]
    lines = next(f["lines"] for name, f in files.items() if name.endswith("prog.py"))
    python = sum(line["n_cpu_percent_python"] for line in lines)
    system = sum(line["n_sys_percent"] for line in lines)
    assert python > 3 * system, f"{python:.0f}% Python, {system:.0f}% system"
