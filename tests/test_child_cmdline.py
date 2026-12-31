"""Regression tests for child-process cmdline propagation (issue #1022).

Scalene wraps `sys.executable` with a shell/batch alias so that any Python
subprocess spawned by the profiled program (pytest-xdist workers,
multiprocessing pools, `subprocess.run([sys.executable, ...])`, etc.) is
itself run under Scalene. The alias embeds the parent's scope-affecting
flags (`--profile-all`, `--profile-only`, `--profile-exclude`,
`--profile-system-libraries`, `--stacks`, `--no-async`) so that children
collect samples under the same rules as the parent.

Before this fix, only `--gpu`/`--memory`/`--cpu-only`/`--program-path` were
forwarded; a child launched with `--profile-all` from the parent would
default to `profile_all=False`, filter out every user-code sample, and
either drop everything silently or print "did not run long enough".
"""

import argparse
import pathlib
import subprocess
import sys
import tempfile
import textwrap

import pytest

from scalene.scalene_arguments import (
    CHILD_PROPAGATED_ARGS,
    ChildArgSpec,
    _set_defaults,
    _validate_child_propagated_args,
)
from scalene.scalene_profiler import Scalene


def _ns(**kwargs):
    ns = argparse.Namespace(
        cpu=True,
        gpu=False,
        memory=False,
        use_virtual_time=False,
        profile_all=False,
        profile_system_libraries=False,
        stacks=True,
        async_profile=True,
        profile_only="",
        profile_exclude="",
    )
    for k, v in kwargs.items():
        setattr(ns, k, v)
    return ns


# ---------------------------------------------------------------------------
# Unit tests for the cmdline builder
# ---------------------------------------------------------------------------


def test_profile_all_propagated():
    cmdline = Scalene._build_child_cmdline(_ns(profile_all=True), "/tmp", 42)
    assert "--profile-all" in cmdline


def test_profile_all_not_propagated_when_unset():
    cmdline = Scalene._build_child_cmdline(_ns(), "/tmp", 42)
    assert "--profile-all" not in cmdline


def test_profile_scope_filters_propagated():
    cmdline = Scalene._build_child_cmdline(
        _ns(
            profile_only="mypkg,utils",
            profile_exclude="tests",
            profile_system_libraries=True,
        ),
        "/tmp",
        42,
    )
    quote = '"' if sys.platform == "win32" else "'"
    assert f"--profile-only={quote}mypkg,utils{quote}" in cmdline
    assert f"--profile-exclude={quote}tests{quote}" in cmdline
    assert "--profile-system-libraries" in cmdline


def test_stacks_propagation_only_when_disabled():
    # stacks defaults to True; the run subcommand has no --stacks default-
    # preserving form to re-enable it, so we only emit --no-stacks.
    enabled = Scalene._build_child_cmdline(_ns(stacks=True), "/tmp", 42)
    disabled = Scalene._build_child_cmdline(_ns(stacks=False), "/tmp", 42)
    assert "--no-stacks" not in enabled
    assert "--stacks" not in enabled
    assert "--no-stacks" in disabled


def test_async_propagation_only_when_disabled():
    # async_profile defaults to True and the run subcommand has no --async
    # default-preserving form to re-enable it, so we only emit --no-async.
    enabled = Scalene._build_child_cmdline(_ns(async_profile=True), "/tmp", 42)
    disabled = Scalene._build_child_cmdline(_ns(async_profile=False), "/tmp", 42)
    assert "--no-async" not in enabled
    assert "--no-async" in disabled


def test_pid_and_separator_always_present():
    cmdline = Scalene._build_child_cmdline(_ns(), "", 12345)
    assert cmdline.rstrip().endswith("--pid=12345 ---")


def test_program_path_quoted():
    cmdline = Scalene._build_child_cmdline(_ns(), "/my/project", 1)
    quote = '"' if sys.platform == "win32" else "'"
    assert f"--program-path={quote}/my/project{quote}" in cmdline


def test_cpu_only_when_cpu_and_no_mem_or_gpu():
    cmdline = Scalene._build_child_cmdline(
        _ns(cpu=True, memory=False, gpu=False), "", 1
    )
    assert "--cpu-only" in cmdline


def test_cpu_only_suppressed_when_memory_or_gpu_on():
    cmdline_mem = Scalene._build_child_cmdline(_ns(cpu=True, memory=True), "", 1)
    cmdline_gpu = Scalene._build_child_cmdline(_ns(cpu=True, gpu=True), "", 1)
    assert "--cpu-only" not in cmdline_mem
    assert "--cpu-only" not in cmdline_gpu


# ---------------------------------------------------------------------------
# Tests for the declarative spec table
# ---------------------------------------------------------------------------


def test_child_arg_specs_reference_known_attrs():
    """Every spec must name an attribute that ScaleneArguments actually
    has, so a typo can't silently disable propagation."""
    known = set(_set_defaults().keys()) | {"off", "on"}
    for spec in CHILD_PROPAGATED_ARGS:
        assert spec.attr in known, (
            f"{spec.attr!r} is not a Scalene argument; fix the spec or "
            f"add the attribute to ScaleneArgumentsDict."
        )


def test_validate_rejects_unknown_attr(monkeypatch):
    bad = CHILD_PROPAGATED_ARGS + (ChildArgSpec("not_a_real_arg", "--bogus"),)
    monkeypatch.setattr(
        "scalene.scalene_arguments.CHILD_PROPAGATED_ARGS", bad
    )
    with pytest.raises(ValueError, match="not_a_real_arg"):
        _validate_child_propagated_args()


# ---------------------------------------------------------------------------
# Integration test: verify the alias script actually embeds --profile-all.
# This catches regressions in the path from _build_child_cmdline through
# redirect_python into the on-disk alias file.
# ---------------------------------------------------------------------------


_DUMP_ALIAS = textwrap.dedent("""\
    import sys
    print("__ALIAS_START__")
    with open(sys.executable, "r", encoding="utf-8", errors="replace") as f:
        print(f.read())
    print("__ALIAS_END__", flush=True)
""")


def _run_scalene_and_capture_alias(*extra_flags):
    """Run `scalene run ... script.py` where script.py prints its sys.executable
    (the alias) contents, and return the alias body."""
    with tempfile.TemporaryDirectory(prefix="scalene_1022_") as tmp:
        tmp = pathlib.Path(tmp)
        script = tmp / "dump_alias.py"
        script.write_text(_DUMP_ALIAS)
        outfile = tmp / "profile.json"

        cmd = [
            sys.executable,
            "-m",
            "scalene",
            "run",
            "--cpu-only",
            "-o",
            str(outfile),
            *extra_flags,
            str(script),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        out = proc.stdout
        if "__ALIAS_START__" not in out or "__ALIAS_END__" not in out:
            pytest.skip(
                "Scalene bootstrap failed in this environment; "
                f"rc={proc.returncode} stderr={proc.stderr[-400:]}"
            )
        start = out.index("__ALIAS_START__") + len("__ALIAS_START__")
        end = out.index("__ALIAS_END__")
        return out[start:end]


def test_alias_forwards_profile_all():
    """Regression for #1022: the alias must carry --profile-all when the
    parent was invoked with it, so xdist/multiprocessing children keep the
    same profiling scope."""
    alias = _run_scalene_and_capture_alias("--profile-all")
    assert "--profile-all" in alias, f"alias body was: {alias!r}"


def test_alias_omits_profile_all_when_parent_omits_it():
    alias = _run_scalene_and_capture_alias()
    assert "--profile-all" not in alias, f"alias body was: {alias!r}"


def test_cpu_sampling_rate_propagated():
    cmdline = Scalene._build_child_cmdline(_ns(cpu_sampling_rate=0.1), "", 1)
    quote = '"' if sys.platform == "win32" else "'"
    assert f"--cpu-sampling-rate={quote}0.1{quote}" in cmdline


def test_child_uses_parent_cpu_sampling_rate():
    """A Python subprocess must sample at the rate given to the parent, not
    at the default one."""
    with tempfile.TemporaryDirectory(prefix="scalene_rate_") as tmp:
        tmp = pathlib.Path(tmp)
        child = tmp / "child.py"
        child.write_text(textwrap.dedent("""\
            from scalene.scalene_profiler import Scalene

            print("CHILD RATE", Scalene._Scalene__args.cpu_sampling_rate)
        """))
        script = tmp / "parent.py"
        script.write_text(textwrap.dedent(f"""\
            import subprocess
            import sys

            subprocess.run([sys.executable, {str(child)!r}], check=True)
        """))
        cmd = [
            sys.executable,
            "-m",
            "scalene",
            "run",
            "--cpu-only",
            "--cpu-sampling-rate=0.1",
            "-o",
            str(tmp / "profile.json"),
            str(script),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        assert "CHILD RATE 0.1" in proc.stdout, (
            f"rc={proc.returncode}\nstdout={proc.stdout[-1000:]}\n"
            f"stderr={proc.stderr[-2000:]}"
        )


def test_allocation_sampling_window_propagated():
    """Regression for #1153: the child must see the same allocation
    sampling window as the parent. Otherwise its setup_preload sees
    SCALENE_ALLOCATION_SAMPLING_WINDOW (inherited from the parent) differ
    from its own default and re-execs itself, which broke multiprocessing
    spawn workers."""
    cmdline = Scalene._build_child_cmdline(
        _ns(allocation_sampling_window=10485773), "", 1
    )
    quote = '"' if sys.platform == "win32" else "'"
    assert f"--allocation-sampling-window={quote}10485773{quote}" in cmdline


def test_alias_forwards_allocation_sampling_window():
    alias = _run_scalene_and_capture_alias("--allocation-sampling-window=10485773")
    assert "--allocation-sampling-window=" in alias, f"alias body was: {alias!r}"
    assert "10485773" in alias, f"alias body was: {alias!r}"


_SPAWN_POOL = textwrap.dedent("""\
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor

    def square(value):
        return value * value

    if __name__ == "__main__":
        ctx = mp.get_context("spawn")
        with ProcessPoolExecutor(max_workers=2, mp_context=ctx) as pool:
            print("RESULT", list(pool.map(square, range(4))), flush=True)
""")


@pytest.mark.skipif(sys.platform == "win32", reason="memory profiling via preload")
def test_spawn_pool_with_custom_allocation_sampling_window():
    """Regression for #1153: a spawn-based ProcessPoolExecutor must not
    break (BrokenProcessPool / EBADF in spawn_main) when a non-default
    --allocation-sampling-window is used."""
    with tempfile.TemporaryDirectory(prefix="scalene_1153_") as tmp:
        tmp = pathlib.Path(tmp)
        script = tmp / "spawn_pool.py"
        script.write_text(_SPAWN_POOL)
        cmd = [
            sys.executable,
            "-m",
            "scalene",
            "run",
            "--memory",
            "--allocation-sampling-window=10485773",
            "-o",
            str(tmp / "profile.json"),
            str(script),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        assert "Bad file descriptor" not in proc.stderr, proc.stderr[-2000:]
        assert "BrokenProcessPool" not in proc.stderr, proc.stderr[-2000:]
        assert "RESULT [0, 1, 4, 9]" in proc.stdout, (
            f"rc={proc.returncode}\nstdout={proc.stdout[-1000:]}\n"
            f"stderr={proc.stderr[-2000:]}"
        )


def test_leak_detector_propagation_only_when_disabled():
    # Children merge their leak scores into the parent's profile (#1181), so
    # a parent with the leak detector off (e.g. from a YAML config) turns it
    # off in them; on is the default and needs no flag.
    enabled = Scalene._build_child_cmdline(
        _ns(memory_leak_detector=True), "/tmp", 42
    )
    disabled = Scalene._build_child_cmdline(
        _ns(memory_leak_detector=False), "/tmp", 42
    )
    assert "--no-memory-leak-detector" not in enabled
    assert "--no-memory-leak-detector" in disabled


def test_no_memory_leak_detector_flag_parses():
    from scalene.scalene_parseargs import ScaleneParseArgs

    argv = sys.argv
    try:
        sys.argv = ["scalene", "run", "--no-memory-leak-detector", "prog.py"]
        args, _ = ScaleneParseArgs.parse_args()
    finally:
        sys.argv = argv
    assert args.memory_leak_detector is False


def test_windows_worker_command_line():
    """On Windows, multiprocessing's own command runs under Scalene (and puts
    each argument in quotes, which a final backslash would escape)."""
    from scalene.scalene_windows_spawn import profiled_command_line

    command = ["python.exe", "-X", "utf8", "-c", "spawn_main()", "--multiprocessing-fork"]
    args = ["--cpu-only", "--program-path=C:\\", "--pid=42", "---"]
    assert profiled_command_line(command, args) == [
        "python.exe", "-X", "utf8",
        "-m", "scalene", "run",
        "--cpu-only", "--program-path=C:\\\\", "--pid=42", "---",
        "-c", "spawn_main()", "--multiprocessing-fork",
    ]
