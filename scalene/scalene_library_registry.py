"""Registry for managing multiple library profilers.

This module is separate from scalene_library_profiler to avoid cyclic imports.
The registry imports profiler implementations, while profiler implementations
import only the base classes from scalene_library_profiler.
"""

from __future__ import annotations

import contextlib
import importlib.abc
import importlib.machinery
import importlib.util
import sys
import threading
from types import ModuleType
from typing import Callable, ContextManager, Sequence

from scalene.scalene_library_profiler import ScaleneLibraryProfiler


class _ImportWatcher(importlib.abc.MetaPathFinder):
    """Calls ``on_import(name)`` once one of ``names`` has been imported.

    Sits at the front of ``sys.meta_path``. For a watched module it finds
    the real spec through the other finders and wraps that loader's
    ``exec_module``, so the callback runs right after the module's code has
    finished executing, in the importing thread and outside any signal
    handler. The wrapper is removed again once the module has run, so the
    module keeps its ordinary loader.
    """

    def __init__(self, names: Sequence[str], on_import: Callable[[str], None]) -> None:
        self._names = set(names)
        self._on_import = on_import
        self._lock = threading.Lock()
        self._busy: set[str] = set()

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> importlib.machinery.ModuleSpec | None:
        with self._lock:
            if fullname not in self._names or fullname in self._busy:
                return None
            self._busy.add(fullname)
        try:
            # Ask the remaining finders; the _busy guard skips us.
            spec = importlib.util.find_spec(fullname)
        except (ImportError, ValueError):
            spec = None
        finally:
            with self._lock:
                self._busy.discard(fullname)
        loader = spec.loader if spec is not None else None
        exec_module = getattr(loader, "exec_module", None)
        if spec is None or exec_module is None:
            return None

        def run_then_notify(module: ModuleType) -> None:
            if module.__name__ != fullname:
                # A loader shared with other modules (e.g. a zipimporter)
                # loading one of them, perhaps a submodule mid-import.
                exec_module(module)
                return
            try:
                exec_module(module)
            finally:
                with contextlib.suppress(AttributeError):
                    delattr(loader, "exec_module")
            self._on_import(fullname)

        loader.exec_module = run_then_notify  # type: ignore[method-assign,union-attr]
        return spec

    def unwatch(self, name: str) -> None:
        with self._lock:
            self._names.discard(name)


class LibraryProfilerRegistry:
    """Registry for managing multiple library profilers.

    This class discovers available profilers, manages their lifecycle,
    and aggregates their timing data.
    """

    def __init__(self) -> None:
        self._profilers: list[ScaleneLibraryProfiler] = []
        self._initialized: bool = False
        # Profilers waiting for the program to import their library, by
        # module name, and the import hook that waits for them.
        self._pending: dict[str, list[ScaleneLibraryProfiler]] = {}
        self._watcher: _ImportWatcher | None = None
        # Wraps a profiler start that happens while the program runs.
        self._start_context: Callable[[], ContextManager[None]] | None = None

    def register(self, profiler: ScaleneLibraryProfiler) -> None:
        """Register a profiler if its library is available.

        Args:
            profiler: The profiler instance to register.
        """
        if profiler.is_available():
            self._profilers.append(profiler)

    def initialize(self) -> None:
        """Initialize the registry with all available profilers.

        This method discovers and registers all available library profilers.
        Call this once before profiling starts.
        """
        if self._initialized:
            return

        # Import profilers here to allow graceful handling when libraries aren't installed
        from scalene.scalene_torch import TorchProfiler

        # Register PyTorch profiler
        torch_profiler = TorchProfiler()
        self.register(torch_profiler)

        # Register JAX profiler if available
        try:
            from scalene.scalene_jax import JaxProfiler

            jax_profiler = JaxProfiler()
            self.register(jax_profiler)
        except ImportError:
            pass  # JAX not installed, skip

        # Register TensorFlow profiler if available
        try:
            from scalene.scalene_tensorflow import TensorFlowProfiler

            tf_profiler = TensorFlowProfiler()
            self.register(tf_profiler)
        except ImportError:
            pass  # TensorFlow not installed, skip

        self._initialized = True

    def start_all(
        self, start_context: Callable[[], ContextManager[None]] | None = None
    ) -> None:
        """Start the profilers of libraries the program has imported, and
        start the others once it imports their library.

        A library profiler costs a lot: importing the library takes
        seconds, and its profiler slows the program down. So it starts only
        once the program has imported the library itself (#1177).
        Those later starts run inside ``start_context()``, if given, so the
        profiler can keep the start's own cost (e.g. CUDA tracing setup,
        ~0.85 s on an NVIDIA T4G) out of the program's profile.
        """
        self._pending.clear()
        self._start_context = start_context
        for profiler in self._profilers:
            name = profiler.module_name
            if not name or name in sys.modules:
                profiler.start()
            else:
                self._pending.setdefault(name, []).append(profiler)
        if self._pending and self._watcher is None:
            self._watcher = _ImportWatcher(list(self._pending), self._on_import)
            sys.meta_path.insert(0, self._watcher)

    def _on_import(self, name: str) -> None:
        """Start the profilers waiting for module ``name``."""
        if self._watcher is not None:
            self._watcher.unwatch(name)
        profilers = self._pending.pop(name, [])
        if profilers:
            ctx = self._start_context
            with ctx() if ctx is not None else contextlib.nullcontext():
                for profiler in profilers:
                    with contextlib.suppress(Exception):
                        profiler.start()
        if not self._pending:
            self._remove_watcher()

    def _remove_watcher(self) -> None:
        if self._watcher is not None:
            with contextlib.suppress(ValueError):
                sys.meta_path.remove(self._watcher)
            self._watcher = None

    def stop_all(self) -> None:
        """Stop all registered profilers."""
        self._remove_watcher()
        self._pending.clear()
        for profiler in self._profilers:
            profiler.stop()

    def clear_all(self) -> None:
        """Clear timing data from all profilers."""
        for profiler in self._profilers:
            profiler.clear()

    def get_profilers(self) -> list[ScaleneLibraryProfiler]:
        """Get all registered profilers."""
        return self._profilers

    def get_line_time(self, filename: str, lineno: int) -> float:
        """Get total CPU time across all profilers for a source line.

        Args:
            filename: The source file path
            lineno: The line number

        Returns:
            Total CPU time in seconds from all library profilers.
        """
        return sum(p.get_line_time(filename, lineno) for p in self._profilers)

    def get_gpu_line_time(self, filename: str, lineno: int) -> float:
        """Get total GPU time across all profilers for a source line.

        Args:
            filename: The source file path
            lineno: The line number

        Returns:
            Total GPU time in seconds from all library profilers.
        """
        return sum(p.get_gpu_line_time(filename, lineno) for p in self._profilers)
