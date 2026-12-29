"""Scalene's CPU signal handler never runs inside another call of itself.

CPython runs Python signal handlers at any safe point, including inside
another Python signal handler. In wall-clock mode Scalene's timer reloads
every second until the handler re-arms it, so a handler call that took
longer (stopping and parsing a torch profiler window) was entered again, and
each nested call re-armed the 10 ms timer: nested calls kept restarting the
torch profiler while the outer call was parsing it, until CI ran out of
memory.

The nested signal can also be the one the outer call just armed, if it fires
before that call returns. The outer call must then arm the one-shot timer
again, or no sample is taken until the one-second backup reload.
"""

import pytest

from scalene.scalene_profiler import Scalene


@pytest.fixture
def rearmed(monkeypatch):
    """The intervals the timer is armed with (without arming a real one)."""
    intervals = []

    class Manager:
        def restart_timer(self, interval):
            intervals.append(interval)

    monkeypatch.setattr(Scalene, "_Scalene__signal_manager", Manager())
    monkeypatch.setattr(Scalene, "_Scalene__last_cpu_interval", 0.01)
    monkeypatch.setattr(Scalene, "_Scalene__nested_cpu_signal", False)
    return intervals


@pytest.fixture
def body(monkeypatch, rearmed):
    calls = []
    monkeypatch.setattr(
        Scalene,
        "_cpu_signal_handler",
        staticmethod(lambda signum, frame: calls.append(signum)),
    )
    monkeypatch.setattr(Scalene, "_Scalene__in_cpu_signal_handler", False)
    return calls


def test_nested_call_returns_at_once(body, monkeypatch):
    def outer(signum, frame):
        body.append(("outer", signum))
        Scalene.cpu_signal_handler(signum, frame)  # what a nested signal does

    monkeypatch.setattr(Scalene, "_cpu_signal_handler", staticmethod(outer))
    Scalene.cpu_signal_handler(14, None)
    assert body == [("outer", 14)]
    Scalene.cpu_signal_handler(14, None)  # the next signal is handled again
    assert body == [("outer", 14), ("outer", 14)]


def test_guard_is_released_after_an_exception(body, monkeypatch):
    def failing(signum, frame):
        raise RuntimeError("boom")

    monkeypatch.setattr(Scalene, "_cpu_signal_handler", staticmethod(failing))
    with pytest.raises(RuntimeError):
        Scalene.cpu_signal_handler(14, None)
    assert Scalene._Scalene__in_cpu_signal_handler is False


def test_handler_runs_when_not_nested(body):
    Scalene.cpu_signal_handler(14, None)
    Scalene.cpu_signal_handler(14, None)
    assert body == [14, 14]


def test_timer_is_rearmed_only_after_a_nested_signal(body, rearmed, monkeypatch):
    def outer(signum, frame):
        Scalene.cpu_signal_handler(signum, frame)
        assert rearmed == []  # not while the outer call is still running

    monkeypatch.setattr(Scalene, "_cpu_signal_handler", staticmethod(outer))
    Scalene.cpu_signal_handler(14, None)
    assert rearmed == [0.01]

    monkeypatch.setattr(
        Scalene, "_cpu_signal_handler", staticmethod(lambda signum, frame: None)
    )
    Scalene.cpu_signal_handler(14, None)
    assert rearmed == [0.01]
