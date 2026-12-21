"""Library profilers start only once the program imports their library (#1177).

Importing torch, JAX, or TensorFlow takes seconds, and their profilers slow
the program down, so Scalene must not load them into programs that don't
use them.
"""

from __future__ import annotations

import contextlib
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Iterator

import pytest

from scalene.scalene_library_profiler import ScaleneLibraryProfiler
from scalene.scalene_library_registry import LibraryProfilerRegistry, _ImportWatcher

FRAMEWORKS = ("torch", "jax", "tensorflow")


class FakeProfiler(ScaleneLibraryProfiler):
    def __init__(self, module_name: str) -> None:
        super().__init__()
        self.module_name = module_name
        self.starts = 0
        self.stops = 0
        self.module_loaded_at_start: bool | None = None

    def is_available(self) -> bool:
        return True

    def start(self) -> None:
        self.starts += 1
        mod = sys.modules.get(self.module_name)
        # The library must have finished running its own code.
        self.module_loaded_at_start = getattr(mod, "LOADED", False)
        self._enabled = True

    def stop(self) -> None:
        self.stops += 1
        self._enabled = False


@pytest.fixture
def fake_lib(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A throwaway package ``fakelib_<n>`` with a submodule."""
    name = f"fakelib_{abs(hash(tmp_path)) % 10**8}"
    pkg = tmp_path / name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from . import sub\nLOADED = True\n")
    (pkg / "sub.py").write_text("VALUE = 42\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    yield name
    for mod in [m for m in sys.modules if m == name or m.startswith(name + ".")]:
        del sys.modules[mod]


def registry_with(profiler: ScaleneLibraryProfiler) -> LibraryProfilerRegistry:
    reg = LibraryProfilerRegistry()
    reg.register(profiler)
    reg._initialized = True
    return reg


def watchers() -> list[object]:
    return [f for f in sys.meta_path if isinstance(f, _ImportWatcher)]


def test_starts_only_after_the_library_is_imported(fake_lib: str) -> None:
    prof = FakeProfiler(fake_lib)
    reg = registry_with(prof)
    reg.start_all()
    try:
        assert prof.starts == 0
        assert len(watchers()) == 1
        mod = __import__(fake_lib)
        assert prof.starts == 1
        assert prof.module_loaded_at_start is True
        assert mod.sub.VALUE == 42
        # The hook is gone, and the module kept its ordinary loader.
        assert watchers() == []
        assert "exec_module" not in vars(mod.__spec__.loader)
    finally:
        reg.stop_all()
    assert prof.stops == 1


def test_importing_a_submodule_starts_it(fake_lib: str) -> None:
    prof = FakeProfiler(fake_lib)
    reg = registry_with(prof)
    reg.start_all()
    try:
        __import__(f"{fake_lib}.sub")
        assert prof.starts == 1
        assert prof.module_loaded_at_start is True
    finally:
        reg.stop_all()


def test_already_imported_library_starts_at_once(fake_lib: str) -> None:
    __import__(fake_lib)
    prof = FakeProfiler(fake_lib)
    reg = registry_with(prof)
    reg.start_all()
    try:
        assert prof.starts == 1
        assert watchers() == []
    finally:
        reg.stop_all()


def test_never_imported_library_never_starts(fake_lib: str) -> None:
    prof = FakeProfiler(fake_lib)
    reg = registry_with(prof)
    reg.start_all()
    reg.stop_all()
    assert watchers() == []
    __import__(fake_lib)
    assert prof.starts == 0


def test_failed_import_does_not_start_and_can_be_retried(
    fake_lib: str, tmp_path: Path
) -> None:
    init = tmp_path / fake_lib / "__init__.py"
    good = init.read_text()
    init.write_text("raise RuntimeError('boom')\n")
    prof = FakeProfiler(fake_lib)
    reg = registry_with(prof)
    reg.start_all()
    try:
        with pytest.raises(RuntimeError):
            __import__(fake_lib)
        assert prof.starts == 0
        init.write_text(good)
        sys.modules.pop(fake_lib, None)
        import importlib

        importlib.invalidate_caches()
        __import__(fake_lib)
        assert prof.starts == 1
    finally:
        reg.stop_all()


def test_scalene_modules_do_not_import_frameworks() -> None:
    code = textwrap.dedent(f"""
        import sys
        import scalene.scalene_profiler
        from scalene.scalene_library_registry import LibraryProfilerRegistry
        reg = LibraryProfilerRegistry()
        reg.initialize()
        reg.start_all()
        loaded = [m for m in {FRAMEWORKS!r} if m in sys.modules]
        reg.stop_all()
        print("LOADED", loaded)
        """)
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=300
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    assert "LOADED []" in proc.stdout, proc.stdout


def test_profiled_program_without_frameworks_does_not_load_them(
    tmp_path: Path,
) -> None:
    prog = tmp_path / "noml.py"
    prog.write_text(
        "import sys\n"
        "x = sum(i * i for i in range(100000))\n"
        f"print('LOADED', [m for m in {FRAMEWORKS!r} if m in sys.modules])\n"
    )
    out = tmp_path / "p.json"
    proc = subprocess.run(
        [sys.executable, "-m", "scalene", "run", "--gpu", "-o", str(out), str(prog)],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr[-3000:]
    assert "LOADED []" in proc.stdout, proc.stdout


TORCH_LATE_IMPORT = """
import sys
assert "torch" not in sys.modules
import torch
from scalene.scalene_profiler import Scalene
# Scalene's TorchProfiler (torch's own profiler runs only in sample windows).
tp = getattr(Scalene, "_Scalene__torch_profiler", None)
print("ENABLED", tp is not None and tp.enabled)
x = torch.randn(64, 64)
for _ in range(50):
    x = torch.tanh(x @ x)
"""


def test_torch_profiler_starts_when_program_imports_torch(tmp_path: Path) -> None:
    pytest.importorskip("torch")
    prog = tmp_path / "late_torch.py"
    prog.write_text(TORCH_LATE_IMPORT)
    proc = subprocess.run(
        [
            sys.executable, "-m", "scalene", "run", "--gpu",
            "-o", str(tmp_path / "p.json"), str(prog),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        cwd=tmp_path,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr[-3000:]
    assert "ENABLED True" in proc.stdout, proc.stdout


def test_start_on_import_runs_inside_the_start_context(fake_lib: str) -> None:
    # Scalene pauses its clock and CPU sampling around these starts, so a
    # slow start (CUDA tracing setup took 0.85 s) isn't charged to the
    # program's import line.
    events: list[str] = []

    class Recording(FakeProfiler):
        def start(self) -> None:
            events.append("start")
            super().start()

    @contextlib.contextmanager
    def paused() -> Iterator[None]:
        events.append("pause")
        yield
        events.append("resume")

    prof = Recording(fake_lib)
    reg = registry_with(prof)
    reg.start_all(paused)
    try:
        assert events == []
        __import__(fake_lib)
        assert events == ["pause", "start", "resume"]
    finally:
        reg.stop_all()


def test_already_imported_library_starts_without_the_start_context(
    fake_lib: str,
) -> None:
    # Started before the program runs: nothing to keep out of the profile.
    __import__(fake_lib)
    events: list[str] = []

    @contextlib.contextmanager
    def paused() -> Iterator[None]:
        events.append("pause")
        yield

    prof = FakeProfiler(fake_lib)
    reg = registry_with(prof)
    reg.start_all(paused)
    reg.stop_all()
    assert prof.starts == 1 and events == []
