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

from scalene.scalene_library_profiler import ScaleneLibraryProfiler

# Check if PyTorch is available at import time
_torch_available = False
_cuda_available = False
_mps_available = False
_torch: Any = None
try:
    import torch

    _torch = torch
    _torch_available = True
    _cuda_available = torch.cuda.is_available()
    # Check for MPS (Apple Silicon GPU) availability
    if hasattr(torch.backends, "mps"):
        _mps_available = torch.backends.mps.is_available()
except ImportError:
    pass


def is_torch_available() -> bool:
    """Check if PyTorch is available."""
    return _torch_available


def is_cuda_available() -> bool:
    """Check if CUDA is available for GPU profiling."""
    return _cuda_available


def is_mps_available() -> bool:
    """Check if MPS (Apple Silicon GPU) is available for GPU profiling."""
    return _mps_available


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

    * short *sample* windows (``_SAMPLE_WINDOW``), whose events are
      processed, cheaply because they are short;
    * *skip* windows in between, which are not processed and last until
      processing fits in ``_PROCESS_BUDGET`` of wall time again.  They
      are capped at ``_MAX_WINDOW`` so memory stays bounded (see #991).

    Per-line totals are scaled by total recorded time / sampled time,
    so they estimate the whole run.
    """

    # Pre-compile the regex used for every stack frame.
    _FRAME_RE = re.compile(r"(.+)\((\d+)\):")
    _MAX_STACK_DEPTH = 10

    # Length of a processed sample window, in seconds.
    _SAMPLE_WINDOW: float = 0.25

    # Longest any window may run before the profiler is restarted to
    # discard its events (bounds memory; see #991).
    _MAX_WINDOW: float = 5.0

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
        self._next_sample_at: float = 0.0
        self._processing_time: float = 0.0
        self._recorded_time: float = 0.0
        self._sampled_time: float = 0.0
        self._windows_total: int = 0
        self._windows_processed: int = 0
        # Set while step() is restarting the profiler, so a re-entrant
        # call (e.g. from a nested signal) doesn't stop it twice.
        self._in_step: bool = False
        # MPS (Apple Silicon GPU) timing
        self._mps_enabled: bool = False
        self._mps_start_time: float = 0.0
        self._mps_total_time: float = 0.0  # Total MPS GPU time in seconds
        # Note: line_times and gpu_line_times are inherited from base class

    def is_available(self) -> bool:
        """Check if PyTorch is available for profiling."""
        return _torch_available

    @property
    def name(self) -> str:
        return "PyTorch"

    def _start_profiler(self) -> bool:
        """Create and enter a new torch profiler instance.

        Returns True on success, False on failure.
        """
        try:
            self._profiler = _torch.profiler.profile(
                activities=self._activities,
                with_stack=True,  # Capture Python call stacks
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
        Memory is bounded by periodically restarting the profiler via
        step(), which processes accumulated events and starts a fresh
        instance.
        See https://github.com/plasma-umass/scalene/issues/991
        """
        if not _torch_available or _torch is None:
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
        if not self._enabled or self._profiler is None:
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
            self._profiler.__exit__(None, None, None)
            # The final window is processed if it is a sample window, or if
            # nothing has been processed yet (so short runs still report).
            self._finish_window(
                self._profiler,
                time.perf_counter() - self._window_start,
                process=self._window_is_sample or self._windows_processed == 0,
            )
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
        # The next sample may start once processing so far fits in the
        # budget: processing_time <= budget * (time since start).
        self._next_sample_at = (
            self._run_start + self._processing_time / self._PROCESS_BUDGET
        )

    def _scale_to_whole_run(self) -> None:
        """Scale per-line times from the sampled windows up to everything
        recorded (by recorded time / sampled time)."""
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
        ``_SAMPLE_WINDOW`` seconds and is processed; a skip window ends
        when the budget allows the next sample (or after ``_MAX_WINDOW``)
        and is discarded.  Time-based, because CPU samples are deferred
        while C code (such as CUDA calls) runs, so a fixed sample count
        can span far more time and events than intended.
        """
        if not self._enabled or self._profiler is None or self._in_step:
            return
        now = time.perf_counter()
        duration = now - self._window_start
        if self._window_is_sample:
            due = duration >= self._SAMPLE_WINDOW
        else:
            due = now >= self._next_sample_at or duration >= self._MAX_WINDOW
        if not due:
            return
        self._in_step = True
        try:
            self._profiler.__exit__(None, None, None)
            self._finish_window(
                self._profiler, duration, process=self._window_is_sample
            )
            # Start a fresh profiler instance immediately
            if not self._start_profiler():
                self._enabled = False
            self._window_start = time.perf_counter()
            self._window_is_sample = self._window_start >= self._next_sample_at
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
