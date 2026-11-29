"""PyTorch profiler integration for Scalene.

This module wraps torch.profiler to capture PyTorch operation timing and
attribute it back to Python source lines, enabling accurate profiling of
JIT-compiled PyTorch code on both CPU and GPU.

See https://github.com/plasma-umass/scalene/issues/908
"""

import contextlib
import re
import time
from typing import Any, List, Tuple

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

    To prevent unbounded memory growth (see #991), the profiler is
    periodically restarted to discard accumulated events.  Only a
    fraction of restart windows are processed (controlled by
    ``_PROCESS_EVERY``) to minimize throughput impact while still
    collecting representative profiling data across the full run.
    """

    # Pre-compile the regex used for every stack frame.
    _FRAME_RE = re.compile(r"(.+)\((\d+)\):")
    _MAX_STACK_DEPTH = 10

    # Restart the profiler every N step() calls to flush accumulated
    # events.  With a ~10ms CPU sampling interval, 100 ≈ every ~1s.
    # Each restart briefly pauses recording while we swap profiler
    # instances.
    _STEP_INTERVAL: int = 100

    # Only process events from every Nth restart window to bound the cost
    # of converting and attributing Kineto events. Non-processed windows
    # are still restarted to bound memory.
    _PROCESS_EVERY: int = 5

    def __init__(self) -> None:
        super().__init__()
        self._profiler: Any = None
        self._gpu_enabled: bool = False
        self._step_count: int = 0
        self._restart_count: int = 0
        self._activities: List[Any] = []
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
            # Process the final batch of events
            self._process_events_from(self._profiler)
        except Exception:
            pass
        finally:
            self._profiler = None
            self._enabled = False
            self._gpu_enabled = False

    def _process_events_from(self, prof: Any) -> None:
        """Extract timing from a profiler instance and attribute to source lines."""
        if prof is None:
            return

        try:
            kineto_results = prof.profiler.kineto_results
            kineto_events = kineto_results.events()
            profiler_api = _torch.autograd.profiler
            cpu_stacks = {}
            for event in kineto_events:
                if event.device_type() != _torch.autograd.DeviceType.CPU:
                    continue
                name = event.name()
                if profiler_api._filter_name(name) or (
                    hasattr(event, "is_python_function")
                    and event.is_python_function()
                ):
                    continue
                stack = tuple(
                    frame
                    for frame in event.stack()
                    if profiler_api._filter_stack_entry(frame)
                )[: self._MAX_STACK_DEPTH]
                if stack:
                    correlation_id = event.correlation_id()
                    # Keep this stack so linked device events can be mapped back
                    # to the Python lines that invoked the operator.
                    cpu_stacks[correlation_id] = stack
                    # Match stack-based attribution: each retained user frame
                    # receives this operator's CPU time, not only the inner frame.
                    self._add_line_time(
                        self.line_times, stack, self._event_duration_us(event)
                    )

            if self._gpu_enabled:
                operator_ancestors = {}

                # Kineto nests TorchOp nodes in this tree. Save ancestor IDs so a
                # CUDA event linked to an operator can also be charged to its
                # enclosing operators, preserving inclusive attribution.
                def collect_operators(
                    nodes: Any, ancestors: Tuple[int, ...] = ()
                ) -> None:
                    for node in nodes:
                        current_ancestors = ancestors
                        if node.tag.name == "TorchOp":
                            current_ancestors += (node.correlation_id,)
                            operator_ancestors[node.correlation_id] = current_ancestors
                        collect_operators(node.children, current_ancestors)

                collect_operators(kineto_results.experimental_event_tree())

                for event in kineto_events:
                    if event.device_type() == _torch.autograd.DeviceType.CPU:
                        continue
                    # This profiler enables CPU and CUDA activities; MPS timing
                    # is collected separately. Link each CUDA event to its op,
                    # then charge all ancestor stacks. One event may therefore
                    # contribute to multiple Python lines (inclusive timings).
                    duration_us = self._event_duration_us(event)
                    if duration_us <= 0:
                        continue
                    linked_id = event.linked_correlation_id()
                    for operator_id in operator_ancestors.get(linked_id, (linked_id,)):
                        operator_stack = cpu_stacks.get(operator_id)
                        if operator_stack:
                            self._add_line_time(
                                self.gpu_line_times, operator_stack, duration_us
                            )
        except Exception:
            # Silently handle any errors during event processing
            pass

    @staticmethod
    def _event_duration_us(event: Any) -> float:
        if hasattr(event, "duration_us"):
            return event.duration_us()
        return event.duration_ns() / 1000

    @classmethod
    def _add_line_time(
        cls, target: Any, stack: Tuple[str, ...], duration_us: float
    ) -> None:
        for frame_str in stack:
            match = cls._FRAME_RE.match(frame_str)
            if match and match.group(1) != "<string>":
                target[match.group(1)][int(match.group(2))] += duration_us

    def step(self) -> None:
        """Periodically restart the profiler to bound memory usage.

        Called on every CPU signal (~10ms).  Every ``_STEP_INTERVAL``
        calls, the current profiler is stopped and a fresh instance
        started.  Events are only processed from every
        ``_PROCESS_EVERY``-th window to minimize throughput impact.
        """
        if not self._enabled or self._profiler is None:
            return
        self._step_count += 1
        if self._step_count < self._STEP_INTERVAL:
            return
        self._step_count = 0
        try:
            # Stop current profiler
            self._profiler.__exit__(None, None, None)
            # Only process events from sampled windows to reduce overhead;
            # non-sampled windows are discarded (memory still bounded).
            if self._restart_count % self._PROCESS_EVERY == 0:
                self._process_events_from(self._profiler)
            self._restart_count += 1
            # Start a fresh profiler instance immediately
            if not self._start_profiler():
                self._enabled = False
        except Exception:
            self._enabled = False
            self._profiler = None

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
