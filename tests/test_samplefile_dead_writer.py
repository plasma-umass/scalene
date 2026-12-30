"""A process killed while writing a sample must not block the others (#551).

The sample log and its lock are shared by a program and the processes it
forks. A child killed (Process.kill(), the OOM killer) in the middle of
writeToFile used to leave the log locked for good: the parent and the other
children then spun at 100% CPU at their next sample.

The harness stops a child at exactly that point by handing writeToFile a
record in a page that can't be read, so that copying it faults with the lock
held.
"""

import os
import shutil
import struct
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HEAP_LAYERS = ROOT / "vendor" / "Heap-Layers"
PRINTF = ROOT / "vendor" / "printf"
CXX = os.environ.get("CXX") or shutil.which("c++") or shutil.which("g++")

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX SampleFile")

needs_harness = [
    pytest.mark.skipif(CXX is None, reason="no C++ compiler"),
    pytest.mark.skipif(
        not (HEAP_LAYERS / "heaplayers.h").exists()
        or not (PRINTF / "printf.cpp").exists(),
        reason="vendored Heap-Layers/printf not fetched",
    ),
]

HARNESS = textwrap.dedent(r"""
    #include <errno.h>
    #include <signal.h>
    #include <stdio.h>
    #include <stdlib.h>
    #include <string.h>
    #include <sys/mman.h>
    #include <sys/wait.h>
    #include <unistd.h>
    #include "samplefile.hpp"

    // Required by the vendored printf (libscalene defines its own).
    extern "C" void _putchar(char c) { fputc(c, stderr); }

    static char* page;
    static size_t page_size;
    static int holding[2];

    static void die(int) { kill(getpid(), SIGKILL); }

    static void pause_then_continue(int) {
      (void)!write(holding[1], "x", 1);
      usleep(500 * 1000);
      mprotect(page, page_size, PROT_READ);
    }

    int main(int argc, char** argv) {
      // argv[1]: directory; argv[2]: "reaped", "zombie" or "alive"
      char sig[1024], lock[1024], init[1024];
      snprintf(sig, sizeof sig, "%s/signal%%d", argv[1]);
      snprintf(lock, sizeof lock, "%s/lock%%d", argv[1]);
      snprintf(init, sizeof init, "%s/init%%d", argv[1]);
      const bool alive = !strcmp(argv[2], "alive");
      SampleFile f(sig, lock, init);

      page_size = sysconf(_SC_PAGESIZE);
      page = (char*)mmap(0, page_size, PROT_READ | PROT_WRITE,
                         MAP_PRIVATE | MAP_ANON, -1, 0);
      strcpy(page, "child\n\n");
      mprotect(page, page_size, PROT_NONE);
      if (pipe(holding) != 0) return 2;

      pid_t child = fork();
      if (child == 0) {
        // macOS reports this fault as SIGBUS.
        signal(SIGSEGV, alive ? pause_then_continue : die);
        signal(SIGBUS, alive ? pause_then_continue : die);
        f.writeToFile(page);
        _exit(0);
      }
      char c;
      if (alive) {
        if (read(holding[0], &c, 1) != 1) return 3;
      } else {
        // Wait for the child to die, but reap it only if asked to.
        siginfo_t info;
        waitid(P_PID, child, &info,
               WEXITED | (strcmp(argv[2], "zombie") ? 0 : WNOWAIT));
        if (info.si_status != SIGKILL) return 4;
      }

      alarm(20);
      char rec[SampleFile::MAX_BUFSIZE] = "parent\n\n";
      errno = 12345;
      f.writeToFile(rec);
      if (errno != 12345) return 5;
      // The lock was released: this doesn't wait.
      f.writeToFile(rec);
      _exit(0);  // skip ~SampleFile, which unlinks the files we inspect
    }
    """)


@pytest.fixture(scope="module")
def harness(tmp_path_factory):
    d = tmp_path_factory.mktemp("deadwriter")
    src = d / "harness.cpp"
    src.write_text(HARNESS)
    exe = d / "harness"
    cmd = [
        CXX,
        "-std=c++14",
        "-O1",
        "-DSCALENE_SAMPLEFILE_MAX_FILE_SIZE=65536",
        f"-I{ROOT / 'src' / 'include'}",
        f"-I{HEAP_LAYERS}",
        f"-I{HEAP_LAYERS / 'utility'}",
        f"-I{PRINTF}",
        str(src),
        str(PRINTF / "printf.cpp"),
        "-o",
        str(exe),
        "-lpthread",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, f"could not build harness:\n{proc.stderr[-2000:]}"
    return exe


def _log(harness, tmp_path, mode):
    proc = subprocess.run(
        [str(harness), str(tmp_path), mode], capture_output=True, text=True, timeout=60
    )
    assert proc.returncode == 0, (proc.returncode, proc.stderr)
    pos = struct.unpack("<Q", next(tmp_path.glob("lock*")).read_bytes()[:8])[0]
    return next(tmp_path.glob("signal*")).read_bytes()[:pos]


@pytest.mark.parametrize(
    "mode", [pytest.param(m, marks=needs_harness) for m in ("reaped", "zombie")]
)
def test_writer_takes_over_from_a_killed_process(harness, tmp_path, mode):
    # The record the child was copying never became part of the log.
    assert _log(harness, tmp_path, mode) == b"parent\nparent\n"


@pytest.mark.parametrize("mode", [pytest.param("alive", marks=needs_harness)])
def test_writer_waits_for_a_live_holder(harness, tmp_path, mode):
    assert _log(harness, tmp_path, mode) == b"child\nparent\nparent\n"


@pytest.mark.parametrize("function", ["get_line_atomic", "get_lines_atomic"])
def test_reader_takes_over_from_a_killed_process(function):
    child = subprocess.Popen([sys.executable, "-c", ""])
    child.wait()
    # In a subprocess, as the old lock would hang the test run.
    code = textwrap.dedent(f"""
        import struct
        from scalene import get_line_atomic
        lock = bytearray(4096)
        struct.pack_into("<Qi", lock, 0, 4, {child.pid})
        out, pos = bytearray(4096), bytearray(16)
        assert get_line_atomic.{function}(lock, b"abc\\n", out, pos, False)
        assert out.startswith(b"abc\\n")
        assert struct.unpack_from("<i", lock, 8)[0] == 0
        """)
    subprocess.run([sys.executable, "-c", code], check=True, timeout=30)
