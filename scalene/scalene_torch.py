"""PyTorch profiler integration for Scalene.

This module wraps torch.profiler to capture PyTorch operation timing and
attribute it back to Python source lines, enabling accurate profiling of
JIT-compiled PyTorch code on both CPU and GPU.

See https://github.com/plasma-umass/scalene/issues/908
"""

import contextlib
import re
import time
from typing import Any

from scalene.scalene_library_profiler import ScaleneLibraryProfiler, module_installed

# torch is imported only when the profiler starts, i.e. once the program
# itself has imported it: importing torch takes seconds, and Scalene must
# not load it into programs that don't use it (#1177).
_cuda_available = False
_mps_available = False
_torch: Any = None

try:
    from scalene._frame_peek import in_trace_callback as _in_trace_callback
except ImportError:  # an extension built before it existed

    def _in_trace_callback() -> bool:
        return False


def _load_torch() -> bool:
    """Import torch (if needed) and record which devices it can use.

    Returns True iff torch is importable.
    """
    global _torch, _cuda_available, _mps_available
    if _torch is not None:
        return True
    try:
        import torch
    except ImportError:
        return False
    _torch = torch
    _cuda_available = torch.cuda.is_available()
    # Check for MPS (Apple Silicon GPU) availability
    if hasattr(torch.backends, "mps"):
        _mps_available = torch.backends.mps.is_available()
    return True


def is_torch_available() -> bool:
    """Check if PyTorch is installed (without importing it)."""
    return module_installed("torch")


def is_cuda_available() -> bool:
    """Check if CUDA is available for GPU profiling (imports torch)."""
    return _load_torch() and _cuda_available


def is_mps_available() -> bool:
    """Check if MPS (Apple Silicon GPU) is available (imports torch)."""
    return _load_torch() and _mps_available


class TorchProfiler(ScaleneLibraryProfiler):
    """Wraps torch.profiler to capture operation timing on CPU and GPU.

    This profiler uses PyTorch's built-in profiling infrastructure with
    stack trace collection to attribute operation time back to the Python
    source lines that initiated them. When CUDA is available, it also
    captures GPU kernel execution time.

    Turning recorded events into per-line times is the expensive part:
    torch builds a Python object per op (``prof.events()``), and its cost
    grows with the number of events.  With many small CUDA ops it
    dominated profiling overhead (on an NVIDIA T4G, a 3.4 s program took
    ~20 s under ``scalene run --gpu``; one window's ``prof.events()``
    alone cost 7 s).  So the run is recorded as alternating windows:

    * short *sample* windows, whose events are processed.  Processing runs
      in the CPU signal handler, so the program waits for it, and its cost
      grows with the events recorded: a 0.25 s window of small CPU ops
      held ~200k events and took 5 s (#1177).  So the first window ends at
      the first CPU sample, and each later one lasts as long as should take
      ``_WINDOW_COST_TARGET`` to process, judging by the previous one, but
      at most twice as long as the previous one was meant to be (from
      ``_FIRST_SAMPLE_WINDOW``) and at most ``_SAMPLE_WINDOW``.  The
      doubling limit matters because a window's cost reflects what the
      program was doing: on CUDA the first window spans device setup, with
      few ops, and the 0.25 s window it led to, in a loop of small ops, took
      1.2 s to stop and process.  A window can only end on a CPU sample,
      and a late one can leave it far longer than asked; one expected to
      cost over ``_MAX_COST_GROWTH`` times as much as the last processed
      window (and over ``_MAX_WINDOW_COST``) is discarded;
    * *skip* windows in between, which last until processing (and
      stopping and restarting torch's profiler) fits in
      ``_PROCESS_BUDGET`` of wall time again.  Torch's profiler is off
      during them: their events would be discarded anyway, and recording
      them is what slowed CUDA programs down (#1177).  This also keeps
      memory bounded (#991).  Stopping torch's profiler for the first time
      is not counted: it is a one-time cost (0.2 s on an NVIDIA T4G, then
      ~1 ms), and counting it kept short programs from being sampled again.

    ``step()`` does nothing while the handler runs inside a trace or
    profile callback.  torch's profile callback (``with_stack``) calls
    ``repr()`` on each C callable the first time a session sees it, which
    can run Python code and so Scalene's signal handler; stopping the
    profiler there freed the state the callback then wrote to, crashing
    in libtorch_python (torch 2.11, Python 3.13; reproduced without
    Scalene).  Guarded, 0 of 90 runs crashed (3 of 30 unguarded with a
    ``with_stack`` first window); it postponed one window end in 24 runs,
    by 24 ms.

    The first window also records no Python stacks (``with_stack=False``),
    so it is not processed, and the next one ends at the next CPU sample.
    Before the guard, this cut crashes from ~25% of ``--gpu`` runs to
    ~0.6%: the first session after ``import torch`` meets the most new
    callables.

    Per-line totals are scaled by total time / sampled time, so they
    estimate the whole run.
    """

    # Pre-compile the regex used for every stack frame.
    _FRAME_RE = re.compile(r"(.+)\((\d+)\):")
    _MAX_STACK_DEPTH = 10

    # Longest a processed sample window may be, in seconds.
    _SAMPLE_WINDOW: float = 0.25

    # How long processing one sample window should take, in seconds.
    _WINDOW_COST_TARGET: float = 0.02

    # Sample windows start from this length (after the first, which ends
    # at the first CPU sample) and at most double each time, in seconds.
    _FIRST_SAMPLE_WINDOW: float = 0.01

    # A sample window that ran long because a CPU sample came late is
    # discarded if processing it is expected to take over _MAX_COST_GROWTH
    # times as long as the last processed window, and over _MAX_WINDOW_COST
    # seconds.  (A window can't be shorter than one CPU sample interval, so
    # with many small ops even the shortest may cost more than the target.)
    _MAX_COST_GROWTH: float = 3.0
    _MAX_WINDOW_COST: float = 0.1

    # Fraction of wall time that event processing may use.
    _PROCESS_BUDGET: float = 0.05

    def __init__(self) -> None:
        super().__init__()
        self._profiler: Any = None
        self._gpu_enabled: bool = False
        self._activities: list[Any] = []
        # Window schedule and budget accounting (see class docstring).
        self._run_start: float = 0.0
        self._window_start: float = 0.0
        self._window_is_sample: bool = True
        # Length of the current/next sample window (adapted to its cost),
        # and processing seconds per second of window (< 0: not known yet).
        self._sample_window: float = 0.0
        self._cost_rate: float = -1.0
        self._last_window_cost: float = 0.0
        self._next_sample_at: float = 0.0
        self._processing_time: float = 0.0
        self._recorded_time: float = 0.0
        self._sampled_time: float = 0.0
        self._windows_total: int = 0
        self._windows_processed: int = 0
        # Whether the current window records Python stacks (all but the
        # first do; see the class docstring).
        self._window_has_stacks: bool = False
        # Set while step() is restarting the profiler, so a re-entrant
        # call (e.g. from a nested signal) doesn't stop it twice.
        self._in_step: bool = False
        # MPS (Apple Silicon GPU) timing
        self._mps_enabled: bool = False
        self._mps_start_time: float = 0.0
        self._mps_total_time: float = 0.0  # Total MPS GPU time in seconds
        # Note: line_times and gpu_line_times are inherited from base class

    module_name = "torch"

    def is_available(self) -> bool:
        """Check if PyTorch is available for profiling."""
        return is_torch_available()

    @property
    def name(self) -> str:
        return "PyTorch"

    def _start_profiler(self) -> bool:
        """Create and enter a new torch profiler instance.

        Returns True on success, False on failure.
        """
        try:
            # The first session records no Python stacks (see the class
            # docstring); later ones do, to attribute ops to lines.
            self._window_has_stacks = self._windows_total > 0
            self._profiler = _torch.profiler.profile(
                activities=self._activities,
                with_stack=self._window_has_stacks,
                record_shapes=False,
            )
            self._profiler.__enter__()
            return True
        except Exception:
            self._profiler = None
            return False

    def start(self) -> None:
        """Start the PyTorch profiler.

        Uses an unscheduled profiler for minimal per-event overhead.
        step() runs it only during short sample windows, processing each
        window's events when it ends (see the class docstring and #991).
        """
        if not _load_torch():
            return
        # step() restarts the profiler from the CPU signal handler, and
        # stopping a with_stack profiler makes torch import
        # torch.profiler.python_tracer on first use. A first-time import
        # inside a signal handler can crash the program's own imports on
        # Python < 3.12 (see tests/test_no_imports_in_signal_handlers.py),
        # so import it now, outside any handler.
        with contextlib.suppress(Exception):
            import torch.profiler.python_tracer  # noqa: F401
        try:
            # Build list of activities to profile
            self._activities = [_torch.profiler.ProfilerActivity.CPU]

            # Add CUDA activity if available
            if _cuda_available:
                self._activities.append(_torch.profiler.ProfilerActivity.CUDA)
                self._gpu_enabled = True

            if not self._start_profiler():
                raise RuntimeError("Failed to start torch profiler")
            self._enabled = True
            self._run_start = self._window_start = time.perf_counter()
            self._window_is_sample = True  # the first window is sampled
            self._sample_window = 0.0  # ends at the first CPU sample
            self._cost_rate = -1.0
            self._last_window_cost = 0.0
            self._next_sample_at = self._run_start
            self._processing_time = 0.0
            self._recorded_time = self._sampled_time = 0.0
            self._windows_total = self._windows_processed = 0

            # Start MPS timing if available (and CUDA is not)
            # This gives us per-process GPU time on Apple Silicon
            if _mps_available and not _cuda_available:
                try:
                    _torch.mps.synchronize()  # Ensure GPU is idle before starting
                    self._mps_start_time = time.perf_counter()
                    self._mps_enabled = True
                except Exception:
                    self._mps_enabled = False
        except Exception:
            # If profiler fails to start, just disable it
            self._enabled = False
            self._gpu_enabled = False
            self._mps_enabled = False
            self._profiler = None

    def stop(self) -> None:
        """Stop the PyTorch profiler and process remaining events."""
        if not self._enabled:
            return

        # Capture MPS timing before stopping profiler
        if self._mps_enabled:
            try:
                _torch.mps.synchronize()  # Wait for all GPU work to complete
                self._mps_total_time = time.perf_counter() - self._mps_start_time
            except Exception:
                self._mps_total_time = 0.0
            finally:
                self._mps_enabled = False

        try:
            duration = time.perf_counter() - self._window_start
            if self._profiler is not None:
                self._profiler.__exit__(None, None, None)
                # The final window is processed if it is a sample window,
                # or if nothing has been processed yet (so short runs
                # still report).
                self._finish_window(
                    self._profiler,
                    duration,
                    process=self._window_is_sample or self._windows_processed == 0,
                )
            else:
                self._finish_window(None, duration, process=False)
            self._scale_to_whole_run()
        except Exception:
            pass
        finally:
            self._profiler = None
            self._enabled = False
            self._gpu_enabled = False

    def _finish_window(self, prof: Any, duration: float, process: bool) -> None:
        """Account for a stopped window of ``duration`` seconds, processing
        its events if ``process``."""
        self._windows_total += 1
        self._recorded_time += duration
        if not process:
            return
        t0 = time.perf_counter()
        self._process_events_from(prof)
        cost = time.perf_counter() - t0
        self._processing_time += cost
        self._sampled_time += duration
        self._windows_processed += 1
        # Size the next sample window so that processing it should take
        # about _WINDOW_COST_TARGET.
        self._last_window_cost = cost
        if duration > 0:
            self._cost_rate = cost / duration
        # At most double the length this window was meant to have.
        longest = min(
            self._SAMPLE_WINDOW,
            2 * max(self._sample_window, self._FIRST_SAMPLE_WINDOW / 2),
        )
        if self._cost_rate > 0:
            self._sample_window = min(
                longest, self._WINDOW_COST_TARGET / self._cost_rate
            )
        else:
            self._sample_window = longest
        self._update_next_sample()

    def _update_next_sample(self) -> None:
        """The next sample may start once processing so far fits in the
        budget: processing_time <= budget * (time since start)."""
        self._next_sample_at = (
            self._run_start + self._processing_time / self._PROCESS_BUDGET
        )

    def _scale_to_whole_run(self) -> None:
        """Scale per-line times from the sampled windows up to the whole
        run (by total time / sampled time)."""
        if self._sampled_time <= 0 or self._recorded_time <= self._sampled_time:
            return
        factor = self._recorded_time / self._sampled_time
        for times in (self.line_times, self.gpu_line_times):
            for per_line in times.values():
                for lineno in per_line:
                    per_line[lineno] *= factor

    def _process_events_from(self, prof: Any) -> None:
        """Extract timing from a profiler instance and attribute to source lines."""
        if prof is None:
            return

        try:
            gpu_timings: dict[int, tuple[Any, float, set[tuple[str, int]]]] = {}
            # PyTorch already resolves duplicates, backward stacks, and CUDA timing.
            for event in prof.events():
                if not event.stack or getattr(event, "is_python_function", False):
                    continue

                cpu_time = event.cpu_time_total
                gpu_time: float | None = None
                if self._gpu_enabled:
                    gpu_time = getattr(event, "device_time_total", None)
                    if gpu_time is None:
                        # Older PyTorch versions use the CUDA-specific name.
                        gpu_time = getattr(event, "cuda_time_total", None)

                gpu_lines: set[tuple[str, int]] = set()
                for frame in event.stack[: self._MAX_STACK_DEPTH]:
                    match = self._FRAME_RE.match(frame)
                    if match is None or match[1] == "<string>":
                        continue
                    filename, line = match[1], int(match[2])
                    if cpu_time > 0:
                        self.line_times[filename][line] += cpu_time
                    if gpu_time is not None and gpu_time > 0:
                        gpu_lines.add((filename, line))
                if gpu_lines and gpu_time is not None:
                    gpu_timings[id(event)] = event, gpu_time, gpu_lines

            for event, gpu_time, gpu_lines in gpu_timings.values():
                lines = gpu_lines.copy()
                parent = getattr(event, "cpu_parent", None)
                while parent is not None and lines:
                    # Legacy and asynchronous ranges don't sum their children's times.
                    if (
                        parent.is_legacy
                        or parent.is_async
                        or not getattr(parent, "use_device", True)
                    ):
                        break
                    parent_timing = gpu_timings.get(id(parent))
                    if parent_timing is not None:
                        _, _, parent_lines = parent_timing
                        lines.difference_update(parent_lines)
                    parent = parent.cpu_parent
                for filename, line in lines:
                    self.gpu_line_times[filename][line] += gpu_time
        except Exception:
            # Silently handle any errors during event processing
            pass

    def step(self) -> None:
        """End the current window when it is due, and start the next.

        Called on every CPU sample.  A sample window ends after
        ``_sample_window`` seconds, and its events are processed; a skip
        window, with torch's profiler off, ends when the budget allows the
        next sample.  Time-based, because CPU samples are deferred while C
        code (such as CUDA calls) runs, so a fixed sample count can span
        far more time and events than intended.
        """
        if not self._enabled or self._in_step:
            return
        now = time.perf_counter()
        duration = now - self._window_start
        if self._window_is_sample:
            due = duration >= self._sample_window
        else:
            due = now >= self._next_sample_at
        if not due:
            return
        # Not while torch's profile callback is running below this handler:
        # stopping the profiler frees the state that callback is writing to.
        if _in_trace_callback():
            return
        self._in_step = True
        try:
            prof = self._profiler
            # Stopping and restarting torch's profiler count against the
            # budget, except around the first window (a one-time cost).
            counted = self._windows_total > 0
            if prof is not None:
                t0 = time.perf_counter()
                prof.__exit__(None, None, None)
                self._profiler = None
                if counted:
                    self._processing_time += time.perf_counter() - t0
                # Discard a window that ran so long (a late CPU sample)
                # that processing it would stall the program.
                affordable = self._cost_rate * duration <= max(
                    self._MAX_WINDOW_COST,
                    self._MAX_COST_GROWTH * self._last_window_cost,
                )
                # The first window has no stacks to attribute ops with.
                self._finish_window(
                    prof, duration, process=affordable and self._window_has_stacks
                )
            else:
                self._finish_window(None, duration, process=False)
            t0 = time.perf_counter()
            self._window_is_sample = t0 >= self._next_sample_at
            if self._window_is_sample:
                if not self._start_profiler():
                    self._enabled = False
                if counted:
                    self._processing_time += time.perf_counter() - t0
                self._update_next_sample()
            self._window_start = time.perf_counter()
        except Exception:
            self._enabled = False
            self._profiler = None
        finally:
            self._in_step = False

    # Note: get_line_time, get_gpu_line_time, has_gpu_timing inherited from base class

    def get_mps_total_time(self) -> float:
        """Get total MPS (Apple Silicon GPU) time in seconds.

        This is the wall-clock time during which GPU work was performed,
        providing per-process GPU timing on Apple Silicon.
        """
        return self._mps_total_time

    def has_mps_timing(self) -> bool:
        """Check if MPS timing was captured."""
        return self._mps_total_time > 0

    def clear(self) -> None:
        """Clear all collected timing data."""
        super().clear()
        self._mps_total_time = 0.0
