import argparse
import platform
import sys
from typing import Any, NamedTuple, Optional, Tuple, TypedDict

from typing_extensions import Unpack


class ScaleneArgumentsDict(TypedDict, total=False):
    cpu: bool
    gpu: bool
    memory: bool
    # collect stack traces?
    stacks: bool
    # mean seconds between interrupts for CPU sampling.
    cpu_percent_threshold: int
    cpu_sampling_rate: float
    # Size of allocation window (sample when footprint increases or decreases by this amount)
    # sync with src/source/libscalene.cpp
    allocation_sampling_window: int
    html: bool
    json: bool
    # Note that Scalene works best with at least 132 columns.
    column_width: int
    malloc_threshold: int
    outfile: Optional[str]
    pid: int
    # if we profile all code or just target code and code in its child directories
    profile_all: bool
    # how long between outputting stats during execution
    profile_interval: float
    # what function pathnames must contain to be output during profiling
    profile_only: str
    profile_exclude: str
    # The root of the directory that has the files that should be profiled
    program_path: str
    # Reduced profile? (Limited to lines with above a threshold amount of activity)
    reduced_profile: bool
    # do we use virtual time or wallclock time (capturing system time and blocking)?
    use_virtual_time: bool
    memory_leak_detector: bool
    # Whether to profile Python system libraries and site-packages
    profile_system_libraries: bool
    web: bool
    no_browser: bool
    port: int
    cli: bool
    # Use legacy PyEval_SetTrace for line tracing instead of sys.monitoring (Python 3.12+)
    use_legacy_tracer: bool
    # Use Python callback for sys.monitoring instead of C callback (Python 3.12+)
    use_python_callback: bool
    # Disable PyTorch and JAX JIT for Python-level profiling (may break torch.jit.load)
    disable_jit: bool
    # Enable async/await profiling
    async_profile: bool


def _set_defaults() -> ScaleneArgumentsDict:
    return {
        "cpu": True,
        "gpu": True,
        "memory": True,
        "stacks": True,
        "cpu_percent_threshold": 1,
        "cpu_sampling_rate": 0.01,
        "allocation_sampling_window": 1048576,
        "html": False,
        "json": True,
        "column_width": 132,
        "malloc_threshold": 100,
        "outfile": None,
        "pid": 0,
        "profile_all": False,
        "profile_interval": float("inf"),
        "profile_only": "",
        "profile_exclude": "",
        "program_path": "",
        "reduced_profile": False,
        "use_virtual_time": False,
        "memory_leak_detector": True,
        "profile_system_libraries": False,
        "web": False,
        "no_browser": True,
        "port": 8088,
        "cli": False,
        "use_legacy_tracer": False,
        "use_python_callback": False,
        "disable_jit": False,
        "async_profile": True,
    }


class ScaleneArguments(argparse.Namespace):
    """Encapsulates all arguments and default values for Scalene."""

    def __init__(self, **kwargs: Unpack[ScaleneArgumentsDict]) -> None:
        super().__init__(**kwargs)
        arg_dict = _set_defaults()
        for key, value in arg_dict.items():
            setattr(self, key, value)
        for key, value in kwargs.items():
            setattr(self, key, value)
        if self.cli or self.json:
            self.web = False
            self.no_browser = True


class ChildArgSpec(NamedTuple):
    """How a Scalene argument propagates to subprocess children.

    The python alias wraps subprocess invocations so children re-run under
    Scalene; each spec describes one flag the parent must forward so the
    child applies the same profiling scope.

    Fields:
        attr: Namespace attribute name (e.g. "profile_all").
        flag: CLI flag the child sees (e.g. "--profile-all").
        takes_value: If True, emit "<flag>=<quoted-value>" when truthy.
                     If False, emit just <flag> based on a boolean.
        invert: If True, emit when attr is *false* (used by --no-async,
                whose dest async_profile defaults to True).
    """

    attr: str
    flag: str
    takes_value: bool = False
    invert: bool = False


# Single source of truth for which run-time arguments must be forwarded
# from the parent profiler to its subprocess children via the python alias.
#
# Add an entry here whenever you introduce a new run-subcommand flag that
# affects what samples a child collects or how it filters them. Output-
# formatting flags (--json, --html, --cli, --outfile, --port, ...) and
# parent-only flags do NOT belong here: the parent merges per-child stats
# and renders the final output itself.
#
# Special cases handled directly in _build_child_cmdline (not listed here):
#   * --cpu-only is derived as (cpu and not memory and not gpu).
#   * --program-path is passed separately because it carries the resolved
#     absolute path computed by Scalene at startup, not args.program_path.
#   * --pid is always emitted with the parent's pid.
CHILD_PROPAGATED_ARGS: Tuple[ChildArgSpec, ...] = (
    ChildArgSpec("off", "--off"),
    ChildArgSpec("use_virtual_time", "--use-virtual-time"),
    ChildArgSpec("gpu", "--gpu"),
    ChildArgSpec("memory", "--memory"),
    ChildArgSpec("profile_all", "--profile-all"),
    ChildArgSpec("profile_system_libraries", "--profile-system-libraries"),
    ChildArgSpec("stacks", "--no-stacks", invert=True),
    ChildArgSpec("async_profile", "--no-async", invert=True),
    # Children merge their leak scores into the parent's profile, so a
    # parent with the leak detector off must turn it off in them too.
    ChildArgSpec("memory_leak_detector", "--no-memory-leak-detector", invert=True),
    ChildArgSpec("profile_only", "--profile-only", takes_value=True),
    ChildArgSpec("profile_exclude", "--profile-exclude", takes_value=True),
    ChildArgSpec("cpu_sampling_rate", "--cpu-sampling-rate", takes_value=True),
    # Not scope-affecting, but must match the parent: the child's
    # setup_preload compares SCALENE_ALLOCATION_SAMPLING_WINDOW (inherited
    # from the parent) against its own args, and on mismatch re-execs
    # itself, which used to break multiprocessing spawn workers (#1153).
    ChildArgSpec(
        "allocation_sampling_window",
        "--allocation-sampling-window",
        takes_value=True,
    ),
)


def _validate_child_propagated_args() -> None:
    # "off" is set dynamically by --on/--off, not in ScaleneArgumentsDict.
    known = set(_set_defaults().keys()) | {"off", "on"}
    for spec in CHILD_PROPAGATED_ARGS:
        if spec.attr not in known:
            raise ValueError(
                f"CHILD_PROPAGATED_ARGS references unknown attribute "
                f"{spec.attr!r}; add it to ScaleneArgumentsDict or remove "
                f"the spec."
            )


_validate_child_propagated_args()
