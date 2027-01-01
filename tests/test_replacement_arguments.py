"""Scalene's replacements must accept what the functions they replace accept.

Scalene swaps out eval(), compile(), Process.join() and signal.signal() while
a program runs. Calls that work in plain Python raised under Scalene, or lost
track of a child process.
"""

import subprocess
import sys
import textwrap

import pytest

CASES = {
    # What "1, 2".split(",") leaves: eval() ignores leading spaces and tabs.
    "eval_leading_whitespace": (
        """
        print([eval(x) for x in "1, 2,\\t3".split(",")], eval(" a", {"a": 4}))
        """,
        "[1, 2, 3] 4",
    ),
    "compile_path_filename": (
        """
        import pathlib

        code = compile("print('ran', __file__)", pathlib.Path("cfg.py"), "exec")
        print(code.co_filename)
        """,
        "cfg.py",
    ),
    "ast_parse_bytes_filename": (
        """
        import ast

        print(len(ast.parse("x = 1", filename=b"cfg.py").body))
        """,
        "1",
    ),
    # exec() and eval() leave the variables of the calling function alone.
    "exec_eval_keep_caller_variables": (
        """
        def f():
            x = 1
            exec("x = 2")
            return x, eval("(x := 3)"), x

        def g():
            try:
                raise KeyError("a")
            except KeyError as e:
                exec("try: 1 / 0\\nexcept ZeroDivisionError as e: pass")
                return repr(e)

        print(f(), g())
        """,
        "(1, 3, 1) KeyError('a')",
    ),
    # A module's or class's variables can still be set.
    "exec_sets_module_and_class_variables": (
        """
        exec("x = 1")

        class C:
            exec("y = 2")

        print(x, C.y)
        """,
        "1 2",
    ),
    "process_join_none": (
        """
        import multiprocessing

        if __name__ == "__main__":
            p = multiprocessing.Process(target=int)
            p.start()
            p.join(timeout=None)
            print(p.exitcode, len(multiprocessing.active_children()))
        """,
        "0 0",
    ),
    # A child that outlives join(timeout) is still an active child. If
    # multiprocessing forgets it, nothing terminates or joins it at exit.
    "process_join_timeout": (
        """
        import multiprocessing
        import time

        if __name__ == "__main__":
            p = multiprocessing.Process(target=time.sleep, args=(60,), daemon=True)
            p.start()
            p.join(0.1)
            p.join(-1)
            print(p.is_alive(), multiprocessing.active_children() == [p])
            p.terminate()
            p.join()
            print(multiprocessing.active_children())
        """,
        "True True\n[]",
    ),
    "real_time_signal": (
        """
        import signal

        signum = signal.SIGRTMIN + 8
        signal.signal(signum, lambda *_: print("handled"))
        signal.raise_signal(signum)
        """,
        "handled",
    ),
}


@pytest.mark.parametrize("name", CASES)
def test_same_result_as_python(tmp_path, name) -> None:
    if name == "real_time_signal" and sys.platform != "linux":
        pytest.skip("no real-time signals")
    code, expected = CASES[name]
    program = tmp_path / "program.py"
    program.write_text(textwrap.dedent(code), encoding="utf-8")
    cmd = [sys.executable, "-m", "scalene", "run", "--cpu-only"]
    cmd += ["-o", str(tmp_path / "profile.json"), str(program)]
    result = subprocess.run(
        cmd, cwd=tmp_path, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert expected in result.stdout.replace("\r\n", "\n"), result.stderr
