"""Profiling multiprocessing's workers on Windows.

Elsewhere, Scalene's alias for the Python executable (redirect_python.py) is
enough: a worker started through it runs under Scalene. On Windows,
multiprocessing passes pipes and locks by duplicating their handles into the
process that CreateProcess() returned, so that process must be the worker
itself, not a .bat file (or a venv's launcher) that starts it. So here
multiprocessing keeps starting the real Python, and only its arguments
change, to run the worker with `-m scalene run`.

Windows has no SIGTERM either: Process.terminate(), which is how leaving a
`with Pool()` block ends the workers, kills them on the spot, along with what
Scalene has recorded. So it first asks a profiled worker to save its
statistics and exit.
"""

from __future__ import annotations

import contextlib
import os
import sys
import threading
from types import ModuleType
from typing import Any, Callable

# How long terminate() waits for a worker to save its statistics.
_SAVE_TIMEOUT_MS = 5000
# The exit code multiprocessing uses, and reports as -SIGTERM.
_TERMINATE = 0x10000
_SAVE_EVENT = "Local\\scalene-save-and-exit-{pid}"
_EVENT_MODIFY_STATE = 0x0002
_INFINITE = 0xFFFFFFFF


def profiled_command_line(command: list[str], scalene_args: list[str]) -> list[str]:
    """Make multiprocessing's `python [flags] -c code ...` run under Scalene."""
    # Popen puts each argument in quotes, so a final backslash would escape
    # the closing one.
    escaped = [
        arg + "\\" * (len(arg) - len(arg.rstrip("\\"))) for arg in scalene_args
    ]
    code = command.index("-c")
    return command[:code] + ["-m", "scalene", "run", *escaped] + command[code:]


class _SysWithRealPython(ModuleType):
    """`sys`, except that `executable` is the real Python and not the alias."""

    def __init__(self, executable: str) -> None:
        super().__init__("sys")
        self.executable = executable

    def __getattr__(self, name: str) -> Any:
        return getattr(sys, name)


def _kernel32() -> Any:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined,unused-ignore]
    kernel32.CreateEventW.restype = wintypes.HANDLE
    kernel32.CreateEventW.argtypes = [
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.BOOL,
        wintypes.LPCWSTR,
    ]
    kernel32.OpenEventW.restype = wintypes.HANDLE
    kernel32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.SetEvent.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    return kernel32


def profile_spawned_workers(scalene_args: list[str]) -> None:
    """Make multiprocessing start its workers under Scalene. Called in the
    parent, while sys.executable is still the real Python."""
    from multiprocessing import popen_spawn_win32 as win32_popen
    from multiprocessing import spawn

    popen_spawn_win32: Any = win32_popen
    kernel32 = _kernel32()
    real_python = sys.executable
    # In a venv, Popen starts the base Python directly (bpo-35797), provided
    # that spawn's executable is sys.executable.
    popen_spawn_win32.sys = _SysWithRealPython(real_python)

    original_command_line = spawn.get_command_line

    def get_command_line(**kwds: Any) -> list[str]:
        command = original_command_line(**kwds)
        # Leave frozen programs, and executables the program chose, alone.
        if spawn.get_executable() != real_python or "-c" not in command:
            return command
        return profiled_command_line(command, scalene_args)

    spawn.get_command_line = get_command_line

    popen = popen_spawn_win32.Popen
    original_terminate = popen.terminate

    def terminate(self: Any) -> None:
        if self.returncode is None:
            # There is no such event if the worker isn't being profiled.
            event = kernel32.OpenEventW(
                _EVENT_MODIFY_STATE, False, _SAVE_EVENT.format(pid=self.pid)
            )
            if event:
                kernel32.SetEvent(event)
                kernel32.CloseHandle(event)
                kernel32.WaitForSingleObject(int(self._handle), _SAVE_TIMEOUT_MS)
        original_terminate(self)

    popen.terminate = terminate


def save_when_terminated(save: Callable[[], None]) -> Callable[[], None]:
    """In a worker: when the parent terminates it, call `save` before exiting.

    Returns a function for the main thread to call when the worker's code has
    ended, before it saves the statistics itself. Pool.terminate() also makes
    idle workers finish, so both can happen at once; if so, only one of them
    may save, and nothing may end the process meanwhile.
    """
    kernel32 = _kernel32()
    saving = threading.Lock()  # never released: whoever gets it saves
    event = kernel32.CreateEventW(
        None, True, False, _SAVE_EVENT.format(pid=os.getpid())
    )

    def wait_and_save() -> None:
        kernel32.WaitForSingleObject(event, _INFINITE)
        if not saving.acquire(blocking=False):
            return  # The main thread is saving, and then exits.
        with contextlib.suppress(Exception):
            save()
        kernel32.TerminateProcess(kernel32.GetCurrentProcess(), _TERMINATE)

    def finishing() -> None:
        # If the other thread is saving, it ends the process: wait for that.
        saving.acquire()

    if event:
        threading.Thread(target=wait_and_save, daemon=True).start()
    return finishing
