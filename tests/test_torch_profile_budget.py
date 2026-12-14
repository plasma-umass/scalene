"""Torch-profiler event processing must stay within its time budget.

Turning recorded torch events into per-line times (torch building a Python
object per op in prof.events()) dominated Scalene's overhead on PyTorch
workloads with many small CUDA ops: on an NVIDIA T4G, a 3.4 s program took
~20 s under ``scalene run --gpu``, and processing one profiler window alone
cost 7 s, because windows were 100 CPU samples long and samples are deferred
while CUDA calls run.  Windows skipped by the old "every 5th window" rule
were also dropped from the totals, under-reporting torch time.

TorchProfiler now records short sample windows that are processed, and
unprocessed skip windows in between that last until processing fits in the
budget again (capped for memory), and scales the totals by recorded time /
sampled time.

These tests drive TorchProfiler with a fake profiler and a fake clock, so
they need neither torch nor a GPU.
"""

from typing import Any, List, Tuple

import pytest

import scalene.scalene_torch as st
from scalene.scalene_torch import TorchProfiler


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeProf:
    """Stands in for torch.profiler.profile; remembers when it ran."""

    def __init__(self, clock: FakeClock, log: List[str]) -> None:
        self.clock = clock
        self.log = log
        self.started = clock.now
        self.ended = clock.now

    def __exit__(self, *args: Any) -> None:
        self.ended = self.clock.now
        self.log.append("exit")


def make_profiler(
    monkeypatch: pytest.MonkeyPatch, cost_per_second: float
) -> Tuple[TorchProfiler, FakeClock, List[str], List[float]]:
    """A TorchProfiler wired to fakes.  Processing a window records 1.0 us of
    torch time per second of window on line ("prog.py", 1), and advances the
    clock by ``cost_per_second`` per second of window (processing cost grows
    with the events recorded)."""
    clock = FakeClock()
    monkeypatch.setattr(st.time, "perf_counter", clock)
    log: List[str] = []
    windows: List[float] = []  # durations of all windows, for assertions
    tp = TorchProfiler()

    def start() -> bool:
        tp._profiler = FakeProf(clock, log)
        return True

    def process(prof: Any) -> None:
        length = prof.ended - prof.started
        tp.line_times["prog.py"][1] += length
        clock.now += cost_per_second * length

    original_finish = tp._finish_window

    def finish(prof: Any, duration: float, process: bool) -> None:
        windows.append(prof.ended - prof.started)
        original_finish(prof, duration, process)

    monkeypatch.setattr(tp, "_start_profiler", start)
    monkeypatch.setattr(tp, "_process_events_from", process)
    monkeypatch.setattr(tp, "_finish_window", finish)
    # What start() sets up, without touching torch.
    start()
    tp._enabled = True
    tp._run_start = tp._window_start = tp._next_sample_at = clock.now
    tp._window_is_sample = True
    return tp, clock, log, windows


def run_program(tp: TorchProfiler, clock: FakeClock, seconds: float, sample_every: float = 0.01) -> None:
    """Advance program time in CPU-sample steps, calling step() each time."""
    end = clock.now + seconds
    while clock.now < end:
        clock.now += sample_every
        tp.step()


def test_processing_stays_within_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    # Processing a window costs 4x the window's length: unbudgeted, that
    # alone would make the run 5x slower.
    tp, clock, _, _ = make_profiler(monkeypatch, cost_per_second=4.0)
    run_program(tp, clock, seconds=200.0)
    tp.stop()
    elapsed = clock.now - tp._run_start
    assert tp._windows_processed >= 2
    # Within budget, plus at most one sample window's processing of slack.
    slack = 4.0 * (TorchProfiler._SAMPLE_WINDOW + 0.01)
    assert tp._processing_time <= TorchProfiler._PROCESS_BUDGET * elapsed + slack


def test_totals_are_scaled_to_the_whole_run(monkeypatch: pytest.MonkeyPatch) -> None:
    tp, clock, _, _ = make_profiler(monkeypatch, cost_per_second=4.0)
    run_program(tp, clock, seconds=100.0)
    tp.stop()
    # Each recorded second carries 1.0 us of torch time; time in skip
    # windows must be accounted for, not dropped.
    assert tp._sampled_time < tp._recorded_time
    assert tp.line_times["prog.py"][1] == pytest.approx(tp._recorded_time)


def test_windows_stay_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    # Very expensive processing makes skip windows want to be long; they are
    # still capped, which keeps memory bounded (#991).
    tp, clock, _, windows = make_profiler(monkeypatch, cost_per_second=100.0)
    run_program(tp, clock, seconds=60.0)
    tp.stop()
    assert max(windows) <= TorchProfiler._MAX_WINDOW + 0.011


def test_cheap_processing_samples_continuously(monkeypatch: pytest.MonkeyPatch) -> None:
    tp, clock, _, _ = make_profiler(monkeypatch, cost_per_second=0.0)
    run_program(tp, clock, seconds=5.0)
    tp.stop()
    assert tp._windows_processed == tp._windows_total
    assert tp.line_times["prog.py"][1] == pytest.approx(tp._recorded_time)


def test_short_run_still_processes_its_only_window(monkeypatch: pytest.MonkeyPatch) -> None:
    # Shorter than one sample window: the single window is processed at
    # stop(), however expensive.
    tp, clock, _, _ = make_profiler(monkeypatch, cost_per_second=1000.0)
    run_program(tp, clock, seconds=0.1)
    tp.stop()
    assert tp._windows_total == tp._windows_processed == 1
    assert tp.line_times["prog.py"][1] == pytest.approx(tp._recorded_time)


def test_reentrant_step_does_not_stop_the_profiler_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tp, clock, log, _ = make_profiler(monkeypatch, cost_per_second=0.0)
    original_exit = FakeProf.__exit__

    def exit_and_reenter(self: FakeProf, *args: Any) -> None:
        original_exit(self, *args)
        # A nested signal arriving mid-restart calls step() again.
        tp.step()

    monkeypatch.setattr(FakeProf, "__exit__", exit_and_reenter)
    clock.now += TorchProfiler._SAMPLE_WINDOW + 0.01
    tp.step()
    assert log == ["exit"]
