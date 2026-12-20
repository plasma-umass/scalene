"""TensorFlow profiler integration for Scalene.

This module wraps tf.profiler.experimental to capture TensorFlow operation
timing and attribute it back to Python source lines. TensorFlow's profiler
writes traces to disk (TensorBoard format), so this integration parses
those traces to extract timing information.

Note: TensorFlow profiling requires TensorBoard trace format parsing,
which provides less detailed per-line attribution than PyTorch.
This is a basic implementation that captures overall timing.

See https://www.tensorflow.org/guide/profiler
"""

from __future__ import annotations

import contextlib
import tempfile
from typing import Any

from scalene.scalene_library_profiler import ChromeTraceProfiler, module_installed

# TensorFlow is imported only when the profiler starts, i.e. once the
# program itself has imported it (#1177).
_tf: Any = None
_gpu_available = False
_tf_version: tuple[int, int] = (0, 0)


def _load_tf() -> bool:
    """Import TensorFlow (if needed) and record its version and whether it
    sees a GPU. Returns True iff it is importable."""
    global _tf, _gpu_available, _tf_version
    if _tf is not None:
        return True
    try:
        import tensorflow as tf
    except ImportError:
        return False
    _tf = tf
    # Check for GPU availability
    with contextlib.suppress(Exception):
        _gpu_available = len(tf.config.list_physical_devices("GPU")) > 0

    # Parse TensorFlow version for compatibility handling
    try:
        version_parts = tf.__version__.split(".")
        major = int(version_parts[0])
        minor = int(version_parts[1].split("rc")[0].split("a")[0].split("b")[0])
        _tf_version = (major, minor)
    except (AttributeError, ValueError, IndexError):
        pass
    return True


def _apply_trace_compatibility_fix() -> None:
    """Apply compatibility fix for TensorFlow 2.21+ trace.enabled issue.

    TF 2.21+ changed trace.enabled from a callable to a bool, but internal
    code still calls enabled(). This wraps it in a lambda to make it callable.
    """
    if not _load_tf() or _tf_version < (2, 21):
        return

    try:
        from tensorflow.python.profiler import trace as _tf_trace

        if hasattr(_tf_trace, "enabled"):
            current = _tf_trace.enabled
            # Only patch if not already patched (check if it's our lambda)
            if (
                not callable(current)
                or not hasattr(current, "__name__")
                or current.__name__ != "<lambda>"
            ):
                if callable(current):
                    _tf_trace.enabled = lambda _f=current: _f()
                else:
                    _tf_trace.enabled = lambda _v=current: _v
    except (ImportError, AttributeError):
        pass


def is_tensorflow_available() -> bool:
    """Check if TensorFlow is installed (without importing it)."""
    return module_installed("tensorflow")


def is_gpu_available() -> bool:
    """Check if GPU is available for TensorFlow (imports it)."""
    return _load_tf() and _gpu_available


class TensorFlowProfiler(ChromeTraceProfiler):
    """Wraps tf.profiler.experimental to capture operation timing.

    TensorFlow's profiler writes traces to a directory in TensorBoard format.
    This profiler creates a temporary directory for traces and attempts
    to parse them to extract timing information.

    Note: TensorFlow's trace format is optimized for TensorBoard visualization
    rather than programmatic access, so per-line attribution is limited
    compared to PyTorch's profiler.
    """

    module_name = "tensorflow"

    def is_available(self) -> bool:
        """Check if TensorFlow is available for profiling."""
        return is_tensorflow_available()

    @property
    def name(self) -> str:
        return "TensorFlow"

    def start(self) -> None:
        """Start the TensorFlow profiler."""
        if not _load_tf():
            return

        # Apply compatibility fix for TF 2.21+ before starting
        _apply_trace_compatibility_fix()

        try:
            # Create a temporary directory for traces
            self._trace_dir = tempfile.mkdtemp(prefix="scalene_tf_")

            # Try to start the profiler. TensorFlow 2.21+ changed the API,
            # so we try multiple approaches for compatibility.
            started = False

            # First, try the simple API without options (works on TF 2.21+)
            try:
                _tf.profiler.experimental.start(self._trace_dir)
                started = True
            except (TypeError, AttributeError):
                pass

            # If that didn't work, try with ProfilerOptions (TF 2.15-2.20)
            if not started:
                try:
                    options = _tf.profiler.experimental.ProfilerOptions(
                        python_tracer_level=1,  # Enable Python tracing
                        host_tracer_level=2,  # Include high-level execution details
                    )
                    _tf.profiler.experimental.start(self._trace_dir, options=options)
                    started = True
                except (TypeError, AttributeError):
                    pass

            if started:
                self._enabled = True
                self._profiling_active = True
            else:
                raise RuntimeError("Could not start TensorFlow profiler")
        except Exception:
            # Profiler failed to start; disable silently to avoid disrupting user code
            self._enabled = False
            self._profiling_active = False
            # Clean up any trace directory that may have been created before failure
            self._cleanup_trace_dir()

    def stop(self) -> None:
        """Stop the TensorFlow profiler and process collected traces."""
        if not self._profiling_active:
            return

        try:
            # Stop profiling
            _tf.profiler.experimental.stop()

            # Process the traces to extract timing
            if self._trace_dir:
                self._process_traces()
        except Exception:
            pass  # Silently handle errors during shutdown to avoid disrupting user code
        finally:
            self._enabled = False
            self._profiling_active = False
            # Clean up trace directory
            self._cleanup_trace_dir()

    def _extract_source_info(
        self, event: dict[str, Any]
    ) -> tuple[str | None, int | None]:
        """Extract Python source file and line from a TensorFlow trace event.

        TensorFlow may include Python stack information in trace events,
        which we use to attribute timing to source lines.

        Args:
            event: A trace event dictionary.

        Returns:
            Tuple of (filename, lineno) or (None, None) if not found.
        """
        args = event.get("args", {})

        # Look for source file/line information in common field names
        filename = args.get("file") or args.get("filename") or args.get("source_file")
        lineno = args.get("line") or args.get("lineno") or args.get("source_line")

        # TensorFlow sometimes includes Python stack in annotations
        if not filename:
            python_stack = args.get("python_stack")
            if python_stack and isinstance(python_stack, list) and python_stack:
                # Take the first frame from the stack
                frame = python_stack[0]
                if isinstance(frame, dict):
                    filename = frame.get("file") or frame.get("filename")
                    lineno = frame.get("line") or frame.get("lineno")

        return filename, lineno
