"""SIGTERM that arrives while Scalene is already stopping must not hang.

multiprocessing's Pool.terminate() sends SIGTERM to workers that may be ending
by themselves. Scalene's handler then runs inside the join() of its own stop()
(issue #290).
"""

import json
import signal
import subprocess
import sys
import textwrap

import pytest

from scalene.scalene_sigqueue import ScaleneSigQueue


def test_nested_stop_joins_once() -> None:
    sigqueue = ScaleneSigQueue(lambda: None)
    joins = []

    class Thread:
        def join(self) -> None:
            joins.append(self)
            if len(joins) == 1:
                sigqueue.stop()  # what the signal handler does

    sigqueue.thread = Thread()
    sigqueue.stop()
    assert len(joins) == 1
    assert sigqueue.thread is None


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGTERM delivery")
def test_sigterm_while_worker_stops(tmp_path) -> None:
    """The profile is saved when SIGTERM arrives while join() holds a lock."""
    program = tmp_path / "program.py"
    program.write_text(
        textwrap.dedent("""
            import collections, multiprocessing, os, signal, threading, time

            def child():
                end = time.perf_counter() + 1
                while time.perf_counter() < end:
                    sum(range(1000))

                locks = collections.defaultdict(threading.Lock)
                join = threading.Thread.join

                def join_with_sigterm(self, timeout=None):
                    # Up to Python 3.12, join() takes a lock of the thread.
                    with locks[self]:
                        if not sent:
                            sent.append(True)
                            os.kill(os.getpid(), signal.SIGTERM)
                        join(self, timeout)

                sent = []
                threading.Thread.join = join_with_sigterm

            if __name__ == "__main__":
                p = multiprocessing.get_context("fork").Process(target=child)
                p.start()
                p.join(20)
                print("exitcode", p.exitcode)
                p.kill()
            """),
        encoding="utf-8",
    )
    cmd = [sys.executable, "-m", "scalene", "run", "--cpu-only"]
    cmd += ["-o", str(tmp_path / "profile.json"), str(program)]
    result = subprocess.run(
        cmd, cwd=tmp_path, capture_output=True, text=True, timeout=120
    )
    assert f"exitcode {-signal.SIGTERM}" in result.stdout, result.stderr
    # Only the child used the CPU.
    profile = json.loads((tmp_path / "profile.json").read_text())
    assert any(f.endswith("program.py") for f in profile["files"])
