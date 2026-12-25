import multiprocessing
import os
import sys
import threading
import time
from typing import Optional

from scalene.scalene_profiler import Scalene

minor_version = sys.version_info.minor


@Scalene.shim
def replacement_pjoin(scalene: Scalene) -> None:
    def replacement_process_join(self, timeout: Optional[float] = None) -> None:  # type: ignore
        """
        A drop-in replacement for multiprocessing.Process.join
        that periodically yields to handle signals
        """
        # print(multiprocessing.process.active_children())
        if minor_version >= 7:
            self._check_closed()
        assert self._parent_pid == os.getpid(), "can only join a child process"
        assert self._popen is not None, "can only join a started process"
        tident = threading.get_ident()
        interval = sys.getswitchinterval()
        if timeout is not None:
            # Like the original, a negative timeout only polls.
            interval = min(max(timeout, 0), interval)
        start_time = time.perf_counter()
        while True:
            scalene.set_thread_sleeping(tident)
            res = self._popen.wait(interval)
            scalene.reset_thread_sleeping(tident)
            if res is not None:
                from multiprocessing.process import _children  # type: ignore

                scalene.remove_child_pid(self.pid)
                _children.discard(self)
                return
            # I think that this should be timeout--
            # Interval is the sleep time per-tic,
            # but timeout determines whether it returns
            if timeout is not None:
                end_time = time.perf_counter()
                if end_time - start_time >= timeout:
                    # Still running, so it stays in _children: that is how
                    # multiprocessing joins or terminates it at exit.
                    return

    multiprocessing.Process.join = replacement_process_join  # type: ignore
