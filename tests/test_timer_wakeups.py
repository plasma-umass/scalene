"""Programs that wait for a signal must not hang under Scalene.

In wall-clock mode (the default) Scalene's SIGALRM timer is one-shot and
re-armed by its Python handler, which also delivers the program's own
setitimer() signals (replacement_signal_fns.py). Two ways that broke:

* Since #1140 the C signal handler re-arms a CPU-time timer while the Python
  handler is pending. Through libscalene's setitimer interposer that counted
  as "Scalene's handler ran", so the EINTR-retry interposer (#1060) retried a
  Python-level wait (select.poll(), select.select()) in C, and CPython never
  ran the handler: a wait for the program's own alarm hung every time.
* If Scalene's signal lands just before a wait begins, CPython only runs the
  handler once the wait ends, and nothing was armed to end it (seen as a hang
  of test/signal_test.py on CI). The timer now reloads every second until the
  handler re-arms it.
"""

# Earlier tests may start Scalene in this process, which replaces
# signal.signal/setitimer with versions that emulate the program's timers;
# the in-process tests below use the real ones, from _signal.
import _signal
import shutil
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Unix timer signals (Windows uses a thread)"
)

HELPER_C = r"""
#include <time.h>
#include <unistd.h>

static double now(void) {
  struct timespec t;
  clock_gettime(CLOCK_MONOTONIC, &t);
  return t.tv_sec + t.tv_nsec / 1e9;
}

/* Busy C code: CPython can't run a Python signal handler until it returns. */
void spin(double seconds) {
  double end = now() + seconds;
  while (now() < end) {
  }
}

/* A timer signal arriving during the spin is handled at the C level only; the
   Python handler stays pending, so the wait begins with the signal already
   spent: the race, every time. */
void spin_then_pause(double seconds) {
  spin(seconds);
  pause();
}
"""


@pytest.fixture(scope="module")
def helper(tmp_path_factory: pytest.TempPathFactory) -> Path:
    cc = next((p for c in ("cc", "clang", "gcc") if (p := shutil.which(c))), None)
    if cc is None:
        pytest.skip("no C compiler")
    d = tmp_path_factory.mktemp("timer_wakeups")
    src = d / "helper.c"
    src.write_text(HELPER_C)
    lib = d / "helper.so"
    subprocess.run(
        [cc, "-shared", "-fPIC", "-O0", "-o", str(lib), str(src)], check=True
    )
    return lib


def _scalene(
    tmp_path: Path, program: str, *options: str
) -> subprocess.CompletedProcess:
    script = tmp_path / "prog.py"
    script.write_text(textwrap.dedent(program))
    try:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "scalene",
                "run",
                *options,
                "-o",
                str(tmp_path / "profile.json"),
                str(script),
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"the program hung under Scalene ({' '.join(options)})")


WAIT_FOR_OWN_ALARM = """
    import os, select, signal

    r, w = os.pipe()
    signal.signal(signal.SIGALRM, lambda *_: os.write(w, b"x"))
    poller = select.poll()
    poller.register(r, select.POLLIN)
    for i in range(10):
        signal.setitimer(signal.ITIMER_REAL, 0.05)
        if i % 2:
            select.select([r], [], [])  # no timeout: only the alarm ends it
        else:
            poller.poll()
        os.read(r, 1)
    print("done")
"""


@pytest.mark.parametrize("options", [(), ("--cpu-only",)], ids=["memory", "cpu-only"])
def test_wait_for_own_alarm(tmp_path: Path, options: tuple) -> None:
    # With memory profiling, libscalene's EINTR interposer is loaded.
    r = _scalene(tmp_path, WAIT_FOR_OWN_ALARM, *options)
    assert r.returncode == 0, r.stderr
    assert "done" in r.stdout


ONE_SHOT_TIMER = """
    import signal, time

    calls = 0

    def handler(*_):
        global calls
        calls += 1

    signal.signal(signal.SIGALRM, handler)
    signal.setitimer(signal.ITIMER_REAL, 0.05)
    while not calls:
        time.sleep(0.01)
    time.sleep(0.5)  # Scalene samples every 10 ms
    print(f"calls: {calls}")
"""


@pytest.mark.parametrize("options", [(), ("--cpu-only",)], ids=["memory", "cpu-only"])
def test_one_shot_timer_fires_once(tmp_path: Path, options: tuple) -> None:
    r = _scalene(tmp_path, ONE_SHOT_TIMER, *options)
    assert r.returncode == 0, r.stderr
    assert "calls: 1" in r.stdout.splitlines()


TIMEOUTS = """
    import signal, time

    class Timeout(Exception):
        pass

    def handler(*_):
        raise Timeout

    # Not inside the `try` itself: on Python 3.13, an exception that a signal
    # handler raises at a loop's jump back skips the `except` around the loop.
    def work(end):
        while time.perf_counter() < end:
            sum(range(1000))

    signal.signal(signal.SIGALRM, handler)
    late = 0
    for _ in range(6):
        start = time.perf_counter()
        signal.setitimer(signal.ITIMER_REAL, 0.1)
        try:
            work(start + 5)
        except Timeout:
            late += time.perf_counter() - start > 0.6
    print(f"late: {late}")
"""


@pytest.mark.parametrize("options", [(), ("--cpu-only",)], ids=["memory", "cpu-only"])
def test_timer_is_rearmed_when_the_handler_raises(
    tmp_path: Path, options: tuple
) -> None:
    """The exception skipped re-arming Scalene's timer, so every timeout but the
    first came with the one-second backup reload."""
    r = _scalene(tmp_path, TIMEOUTS, *options)
    assert r.returncode == 0, r.stderr
    late = next(line for line in r.stdout.splitlines() if line.startswith("late: "))
    # A busy machine may delay one or two; without the fix, five are late.
    assert int(late.split()[1]) <= 2


def test_signal_just_before_a_wait_is_not_lost(tmp_path: Path, helper: Path) -> None:
    r = _scalene(
        tmp_path,
        f"""
        import ctypes
        lib = ctypes.CDLL({str(helper)!r})
        lib.spin_then_pause.argtypes = [ctypes.c_double]
        for _ in range(3):
            lib.spin_then_pause(0.2)  # Scalene samples every 10 ms
        print("done")
        """,
        "--cpu-only",
    )
    assert r.returncode == 0, r.stderr
    assert "done" in r.stdout


def test_reload_is_not_another_sample(helper: Path) -> None:
    """A SIGALRM while the sample is pending only wakes the program."""
    import ctypes

    from scalene.scalene_utility import (
        consume_cpu_signal_arrival,
        install_cpu_signal_timestamper,
        set_cpu_signal_rearm_interval,
    )

    lib = ctypes.CDLL(str(helper))
    lib.spin.argtypes = [ctypes.c_double]
    old = _signal.signal(signal.SIGALRM, lambda *_: None)
    try:
        if not install_cpu_signal_timestamper(signal.SIGALRM):
            pytest.skip("C signal handler unavailable")
        set_cpu_signal_rearm_interval(0)  # no CPU-time arrivals here
        consume_cpu_signal_arrival()
        # Fires every 5 ms throughout 300 ms of C code.
        _signal.setitimer(signal.ITIMER_REAL, 0.005, 0.005)
        lib.spin(0.3)
        _signal.setitimer(signal.ITIMER_REAL, 0)
        arrival = consume_cpu_signal_arrival()
    finally:
        _signal.setitimer(signal.ITIMER_REAL, 0)
        _signal.signal(signal.SIGALRM, old if old is not None else _signal.SIG_DFL)
    assert arrival is not None
    assert len(arrival[2]) == 1


def test_reload_on_another_thread_is_not_another_sample(helper: Path) -> None:
    """A SIGALRM can land on any thread that doesn't block it, so with other
    threads alive, an expiry can arrive while the handler for the previous one
    is still running on the main thread (or is preempted mid-handler). Both
    used to see "no arrival pending" and record one each."""
    import ctypes
    import hashlib
    import threading

    from scalene.scalene_utility import (
        consume_cpu_signal_arrival,
        install_cpu_signal_timestamper,
        set_cpu_signal_rearm_interval,
    )

    lib = ctypes.CDLL(str(helper))
    lib.spin.argtypes = [ctypes.c_double]
    stop = threading.Event()

    def worker() -> None:
        data = b"x" * (1 << 20)
        while not stop.is_set():
            hashlib.sha256(data).digest()  # releases the GIL

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(4)]
    old = _signal.signal(signal.SIGALRM, lambda *_: None)
    counts = []
    try:
        if not install_cpu_signal_timestamper(signal.SIGALRM):
            pytest.skip("C signal handler unavailable")
        set_cpu_signal_rearm_interval(0)
        for t in threads:
            t.start()
        for _ in range(40):
            consume_cpu_signal_arrival()
            _signal.setitimer(signal.ITIMER_REAL, 0.005, 0.005)
            lib.spin(0.05)
            _signal.setitimer(signal.ITIMER_REAL, 0)
            arrival = consume_cpu_signal_arrival()
            counts.append(len(arrival[2]) if arrival else 0)
    finally:
        stop.set()
        _signal.setitimer(signal.ITIMER_REAL, 0)
        _signal.signal(signal.SIGALRM, old if old is not None else _signal.SIG_DFL)
        for t in threads:
            t.join()
    # The bug (#1151) was a second record per expiry burst. Zero is benign:
    # a process-directed SIGALRM can be assigned to a worker thread that
    # isn't running (e.g. on a loaded macOS CI runner); later expiries
    # coalesce into that pending signal, so its handler may run only after
    # the spin and the consume above. The profiler tolerates a missing
    # arrival, so only require that most iterations saw one.
    assert max(counts) <= 1, counts
    assert counts.count(1) >= len(counts) // 2, counts


def test_wall_clock_timer_reloads_until_rearmed() -> None:
    from scalene.scalene_signal_manager import (
        CPU_TIMER_BACKUP_INTERVAL,
        ScaleneSignalManager,
    )

    manager = ScaleneSignalManager()
    manager._ScaleneSignalManager__orig_setitimer = _signal.setitimer  # type: ignore[attr-defined]
    old = _signal.signal(signal.SIGALRM, _signal.SIG_IGN)
    try:
        manager.get_signals().set_timer_signals(use_virtual_time=False)
        manager.restart_timer(100.0)
        value, interval = _signal.getitimer(signal.ITIMER_REAL)
        assert 99 < value <= 100
        assert interval == pytest.approx(CPU_TIMER_BACKUP_INTERVAL)

        # CPU-time mode: one-shot, as before (the C handler re-arms it).
        manager.get_signals().set_timer_signals(use_virtual_time=True)
        manager.restart_timer(100.0)
        assert _signal.getitimer(signal.ITIMER_VIRTUAL)[1] == 0
    finally:
        _signal.setitimer(signal.ITIMER_REAL, 0)
        _signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        _signal.signal(signal.SIGALRM, old if old is not None else _signal.SIG_DFL)


def test_client_timer_one_shot() -> None:
    from scalene.scalene_client_timer import ScaleneClientTimer

    timer = ScaleneClientTimer()
    timer.set_itimer(0.05, 0.0)
    assert timer.yield_next_delay(0.03) == (False, pytest.approx(0.02))
    assert timer.is_set
    # Expired: disarmed by the time the program's handler runs, so that a
    # timer the handler sets stays set.
    assert timer.yield_next_delay(0.03) == (True, 0.0)
    assert not timer.is_set
    assert timer.get_itimer() == (0.0, 0.0)

    timer.set_itimer(0.05, 0.0)
    assert timer.is_set
    assert timer.yield_next_delay(0.06) == (True, 0.0)
    assert not timer.is_set


def test_client_timer_with_interval_keeps_firing() -> None:
    from scalene.scalene_client_timer import ScaleneClientTimer

    timer = ScaleneClientTimer()
    timer.set_itimer(0.05, 0.02)
    assert timer.yield_next_delay(0.06) == (True, 0.02)
    for _ in range(3):
        assert timer.is_set
        assert timer.yield_next_delay(0.01) == (False, pytest.approx(0.01))
        assert timer.yield_next_delay(0.02) == (True, 0.02)
