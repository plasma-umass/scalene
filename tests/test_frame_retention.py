import gc
import signal
import threading
import weakref
from concurrent.futures import ThreadPoolExecutor

import pytest

from scalene import scalene_utility


@pytest.mark.parametrize("use_native", [True, False])
def test_discarded_sample_releases_application_frame(monkeypatch, use_native):
    if use_native and (
        not scalene_utility._has_fast_frames or scalene_utility._is_free_threaded
    ):
        pytest.skip("native collector unavailable")
    monkeypatch.setattr(scalene_utility, "_has_fast_frames", use_native)

    class Payload:
        pass

    def include_frame(filename, name):
        return filename == __file__ and name in {"workload", "sample"}

    def check_frames(frames):
        assert [thread_id for _, thread_id, _ in frames] == [
            threading.main_thread().ident,
            threading.get_ident(),
        ]
        for (selected, _, original), name in zip(frames, ("workload", "sample")):
            assert selected.f_code.co_name == name
            while original is not selected:
                original = original.f_back
                assert original is not None

    def sample():
        check_frames(scalene_utility.compute_frames_to_record(include_frame))

    def workload(worker):
        payload = Payload()
        worker.submit(sample).result()
        return weakref.ref(payload)

    with ThreadPoolExecutor(max_workers=1) as worker:
        was_enabled = gc.isenabled()
        gc.disable()
        try:
            assert workload(worker)() is None
        finally:
            if was_enabled:
                gc.enable()


@pytest.mark.skipif(not hasattr(signal, "SIGUSR1"), reason="needs SIGUSR1")
@pytest.mark.parametrize("keep_local", [False, True])
@pytest.mark.parametrize("use_native", [True, False])
def test_signal_handler_sample_releases_interrupted_frame(
    monkeypatch, use_native, keep_local
):
    # Scalene's CPU sampling path on Linux/macOS: the sample is taken inside a
    # signal handler on the main thread, so the snapshot contains the
    # sampler's own frame and the interrupted application frame above it.
    if use_native and (
        not scalene_utility._has_fast_frames or scalene_utility._is_free_threaded
    ):
        pytest.skip("native collector unavailable")
    monkeypatch.setattr(scalene_utility, "_has_fast_frames", use_native)

    class Payload:
        pass

    def include_frame(filename, name):
        return filename == __file__ and name == "workload"

    def check_frames(frames):
        assert frames and frames[0][0].f_code.co_name == "workload"

    def handler(signum, frame):
        if keep_local:
            # A caller that keeps the sample in a local must not retain it.
            frames = scalene_utility.compute_frames_to_record(include_frame)
            check_frames(frames)
        else:
            # Like cpu_signal_handler: hand the sample straight to the consumer.
            check_frames(scalene_utility.compute_frames_to_record(include_frame))

    def workload():
        payload = Payload()
        signal.raise_signal(signal.SIGUSR1)
        return weakref.ref(payload)

    previous = signal.signal(signal.SIGUSR1, handler)
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        assert workload()() is None
    finally:
        signal.signal(signal.SIGUSR1, previous)
        if was_enabled:
            gc.enable()
