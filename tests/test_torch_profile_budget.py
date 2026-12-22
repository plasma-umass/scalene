"""Torch-profiler event processing must stay within its time budget.

Turning recorded torch events into per-line times (torch building a Python
object per op in prof.events()) dominated Scalene's overhead on PyTorch
workloads with many small CUDA ops: on an NVIDIA T4G, a 3.4 s program took
~20 s under ``scalene run --gpu``, and processing one profiler window alone
cost 7 s, because windows were 100 CPU samples long and samples are deferred
while CUDA calls run.  Windows skipped by the old "every 5th window" rule
were also dropped from the totals, under-reporting torch time.

TorchProfiler now records short sample windows that are processed, with
torch's profiler off in the skip windows in between, which last until
processing fits in the budget again; it scales the totals by total time /
sampled time.  Sample windows are sized so that processing one takes about
_WINDOW_COST_TARGET (#1177).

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
    monkeypatch: pytest.MonkeyPatch,
    cost_per_second: float,
    stackless_first: bool = False,
) -> Tuple[TorchProfiler, FakeClock, List[str], List[Tuple[float, bool]]]:
    """A TorchProfiler wired to fakes.  Processing a window records 1.0 us of
    torch time per second of window on line ("prog.py", 1), and advances the
    clock by ``cost_per_second`` per second of window (processing cost grows
    with the events recorded).  The real first window records no stacks
    and is not processed; with ``stackless_first`` False (most tests, which
    are about sizing sample windows) the fake starts with stacks."""
    clock = FakeClock()
    monkeypatch.setattr(st.time, "perf_counter", clock)
    log: List[str] = []
    # (duration, torch profiler was running) of every window
    windows: List[Tuple[float, bool]] = []
    tp = TorchProfiler()

    def start() -> bool:
        tp._window_has_stacks = tp._windows_total > 0 or not stackless_first
        tp._profiler = FakeProf(clock, log)
        return True

    def process(prof: Any) -> None:
        length = prof.ended - prof.started
        tp.line_times["prog.py"][1] += length
        clock.now += cost_per_second * length

    original_finish = tp._finish_window

    def finish(prof: Any, duration: float, process: bool) -> None:
        windows.append((duration, prof is not None))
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


def test_torch_profiler_runs_only_in_sample_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Very expensive processing makes skip windows long.  Torch's profiler
    # is off during them (recording them slowed CUDA programs ~25%, #1177),
    # so what it records stays short, which also bounds memory (#991).
    tp, clock, log, windows = make_profiler(monkeypatch, cost_per_second=100.0)
    in_skip_window = []
    original_step = tp.step

    def step() -> None:
        original_step()
        if tp._enabled and not tp._window_is_sample:
            in_skip_window.append(tp._profiler is None)

    tp.step = step  # type: ignore[method-assign]
    run_program(tp, clock, seconds=60.0)
    tp.stop()
    recorded = [d for d, running in windows if running]
    skipped = [d for d, running in windows if not running]
    assert skipped and sum(skipped) > 10 * sum(recorded)
    assert max(recorded) <= TorchProfiler._SAMPLE_WINDOW + 0.011
    assert in_skip_window and all(in_skip_window)
    # One exit per recorded window, none for skip windows.
    assert log.count("exit") == len(recorded)


def test_cheap_processing_samples_continuously(monkeypatch: pytest.MonkeyPatch) -> None:
    tp, clock, _, _ = make_profiler(monkeypatch, cost_per_second=0.0)
    run_program(tp, clock, seconds=5.0)
    tp.stop()
    assert tp._windows_processed == tp._windows_total
    assert tp.line_times["prog.py"][1] == pytest.approx(tp._recorded_time)


def test_short_run_still_processes_its_only_window(monkeypatch: pytest.MonkeyPatch) -> None:
    # Over before the first CPU sample ends the first window: the single
    # window is processed at stop(), however expensive.
    tp, clock, _, _ = make_profiler(monkeypatch, cost_per_second=1000.0)
    clock.now += 0.1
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


def test_first_window_ends_at_the_first_sample(monkeypatch: pytest.MonkeyPatch) -> None:
    # A 0.25 s first window of small CPU ops held ~200k events and took 5 s
    # to process, all inside the signal handler (#1177).
    tp, clock, _, windows = make_profiler(monkeypatch, cost_per_second=20.0)
    run_program(tp, clock, seconds=0.01)
    assert [d for d, _ in windows] == [pytest.approx(0.01)]
    assert tp._windows_processed == 1


@pytest.mark.parametrize("cost_per_second", [0.5, 4.0, 20.0, 100.0])
def test_each_processed_window_costs_about_the_target(
    monkeypatch: pytest.MonkeyPatch, cost_per_second: float
) -> None:
    tp, clock, _, windows = make_profiler(monkeypatch, cost_per_second=cost_per_second)
    costs: List[float] = []
    original_process = tp._process_events_from

    def process(prof: Any) -> None:
        t = clock.now
        original_process(prof)
        costs.append(clock.now - t)

    monkeypatch.setattr(tp, "_process_events_from", process)
    run_program(tp, clock, seconds=120.0)
    tp.stop()
    assert len(costs) >= 3
    # After the first, a window lasts until the next CPU sample past its
    # length, so allow one sample interval (0.01 s) of overshoot.
    target = TorchProfiler._WINDOW_COST_TARGET
    for c in costs[1:]:
        assert c <= max(target, cost_per_second * 0.01) + cost_per_second * 0.01 + 1e-9


def test_cheap_windows_grow_to_the_maximum(monkeypatch: pytest.MonkeyPatch) -> None:
    tp, clock, _, windows = make_profiler(monkeypatch, cost_per_second=0.01)
    run_program(tp, clock, seconds=5.0)
    tp.stop()
    assert max(d for d, _ in windows) == pytest.approx(
        TorchProfiler._SAMPLE_WINDOW, abs=0.011
    )


def test_window_left_long_by_a_late_sample_is_discarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Many small ops: even a one-sample (10 ms) window costs 0.2 s.  A CPU
    # sample arriving 0.25 s late once left a window that long, and
    # processing it stalled the program for 5 s.
    tp, clock, _, windows = make_profiler(monkeypatch, cost_per_second=20.0)
    run_program(tp, clock, seconds=0.01)  # first window, processed
    assert tp._windows_processed == 1
    # Wait out the budget, then let the next sample window run long.
    clock.now = tp._next_sample_at
    tp.step()
    assert tp._window_is_sample and tp._profiler is not None
    processing_before = tp._processing_time
    clock.now += 0.25
    tp.step()
    assert tp._windows_processed == 1
    assert tp._processing_time == pytest.approx(processing_before)
    # Its time still counts toward the whole run.
    assert tp._recorded_time >= 0.25
    # Nothing was processed, so the next window starts at once, and one of
    # normal length is processed.
    assert tp._window_is_sample and tp._profiler is not None
    run_program(tp, clock, seconds=0.01)
    assert tp._windows_processed == 2


def test_first_stop_does_not_count_against_the_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stopping torch's profiler the first time took 0.2 s on an NVIDIA T4G
    # (later ~1 ms). Counted, it put the next sample window 3 s away, so a
    # short program's only processed window was its warm-up (#1177).
    tp, clock, _, _ = make_profiler(monkeypatch, cost_per_second=0.0)
    original_exit = FakeProf.__exit__
    exits = []

    def slow_first_exit(self: FakeProf, *args: Any) -> None:
        original_exit(self, *args)
        exits.append(1)
        clock.now += 0.2 if len(exits) == 1 else 0.001

    monkeypatch.setattr(FakeProf, "__exit__", slow_first_exit)
    run_program(tp, clock, seconds=1.0)
    tp.stop()
    assert tp._windows_processed >= 3
    # Only the later (1 ms) stops count.
    assert 0 < tp._processing_time <= 0.001 * len(exits) + 1e-9


def test_cheap_first_window_does_not_size_a_long_second_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On CUDA the first window spans device setup: long (no CPU samples for
    # 150-250 ms) and cheap (few ops).  Sized from it, the next window was
    # the full 0.25 s, landed in a loop of small ops, and took 1.2 s to stop
    # and process (NVIDIA T4G, #1177).  Windows now at most double.
    tp, clock, _, windows = make_profiler(monkeypatch, cost_per_second=0.0)
    clock.now += 0.2  # setup: no CPU samples, nothing to process
    tp.step()
    assert tp._windows_processed == 1
    # Now an expensive phase (many small ops).
    costs: List[float] = []

    def process(prof: Any) -> None:
        length = prof.ended - prof.started
        tp.line_times["prog.py"][1] += length
        clock.now += 4.0 * length
        costs.append(4.0 * length)

    monkeypatch.setattr(tp, "_process_events_from", process)
    run_program(tp, clock, seconds=30.0)
    tp.stop()
    sampled = [d for d, running in windows if running]
    assert sampled[1] <= 2 * TorchProfiler._FIRST_SAMPLE_WINDOW + 0.01 + 1e-9
    assert max(costs) <= 4.0 * (2 * TorchProfiler._FIRST_SAMPLE_WINDOW + 0.01) + 1e-9





def test_first_window_records_no_stacks_and_is_not_processed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Starting a with_stack profiler for the first time while the program
    # runs (at its `import torch`) made later ops crash intermittently in
    # libtorch_python (NVIDIA T4G, #1177), so the first session records no
    # stacks.  Its events can't be attributed: it is not processed, and
    # the next window, with stacks, ends at the next CPU sample.
    tp, clock, _, windows = make_profiler(
        monkeypatch, cost_per_second=0.0, stackless_first=True
    )
    assert not tp._window_has_stacks
    clock.now += 0.2  # setup: no CPU samples
    tp.step()
    assert windows == [(pytest.approx(0.2), True)]
    assert tp._windows_processed == 0
    assert tp._sampled_time == 0
    assert tp._window_has_stacks
    clock.now += 0.01
    tp.step()
    assert tp._windows_processed == 1
    assert tp._sampled_time == pytest.approx(0.01)
    # Unprocessed, the first window still counts toward the run's total
    # time, so totals are scaled up for it.
    assert tp._recorded_time == pytest.approx(0.21)


def test_real_profiler_first_session_has_no_stacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # _start_profiler itself passes with_stack=False only for the first session.
    seen: List[bool] = []

    class FakeProfile:
        def __init__(self, activities: Any, with_stack: bool, record_shapes: bool) -> None:
            seen.append(with_stack)

        def __enter__(self) -> "FakeProfile":
            return self

    class FakeProfiler:
        profile = FakeProfile

    class FakeTorch:
        profiler = FakeProfiler

    monkeypatch.setattr(st, "_torch", FakeTorch)
    tp = TorchProfiler()
    assert tp._start_profiler()
    tp._windows_total = 1
    assert tp._start_profiler()
    assert seen == [False, True]


def test_step_waits_while_a_trace_callback_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # torch's profile callback calls repr() on each new C callable, which can
    # run Python code and so Scalene's signal handler; stopping the profiler
    # there freed the state the callback was writing to (SIGSEGV).  step()
    # leaves the window alone until the next sample outside the callback.
    tp, clock, log, windows = make_profiler(monkeypatch, cost_per_second=0.0)
    inside = [True]
    monkeypatch.setattr(st, "_in_trace_callback", lambda: inside[0])
    clock.now += TorchProfiler._SAMPLE_WINDOW + 0.01
    tp.step()
    assert log == [] and windows == []
    inside[0] = False
    clock.now += 0.01
    tp.step()
    assert log == ["exit"]
    assert [d for d, _ in windows] == [
        pytest.approx(TorchProfiler._SAMPLE_WINDOW + 0.02)
    ]


def test_in_trace_callback_is_true_only_inside_one() -> None:
    import sys

    fp = pytest.importorskip("scalene._frame_peek")
    if not hasattr(fp, "in_trace_callback"):
        pytest.skip("scalene._frame_peek predates in_trace_callback")
    seen: List[bool] = []

    def profile(frame: Any, event: str, arg: Any) -> None:
        if not seen:
            seen.append(fp.in_trace_callback())

    assert fp.in_trace_callback() is False
    old = sys.getprofile()
    sys.setprofile(profile)
    try:
        (lambda: None)()
    finally:
        sys.setprofile(old)
    assert seen == [True]
    assert st._in_trace_callback is fp.in_trace_callback
