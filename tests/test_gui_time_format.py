"""Tests for the GUI's elapsed-time formatter, time_consumed_str in
scalene/scalene-gui/utils.ts (the CLI/JSON counterpart is
ScaleneJSON.time_consumed_str, fixed the same way in #1173).

It used to round minutes and seconds separately, so a carry never reached
the next field: 1 h 31 m 55 s showed as "1h:32m:55.125s" and 119999.6 ms
as "1m:60.000s".
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

UTILS = Path(__file__).resolve().parent.parent / "scalene" / "scalene-gui" / "utils.ts"


def _node_ok() -> bool:
    node = shutil.which("node")
    if node is None:
        return False
    out = subprocess.run([node, "--version"], capture_output=True, text=True).stdout
    major, minor = (int(x) for x in out.strip().lstrip("v").split(".")[:2])
    return (major, minor) >= (22, 6)


CASES = [
    (12.4, "12ms"),
    (999.4, "999ms"),
    (999.6, "1.000s"),  # rounds up into seconds
    (12_345, "12.345s"),
    (59_999.6, "1m:0.000s"),  # carry into minutes
    (111_000, "1m:51.000s"),
    (119_999.6, "2m:0.000s"),  # was "1m:60.000s"
    (3_599_999.6, "1h:0m:0.000s"),  # carry into hours
    (5_515_125, "1h:31m:55.125s"),  # was "1h:32m:55.125s"
]


@pytest.mark.skipif(not _node_ok(), reason="needs Node.js 22.6+ to run utils.ts")
def test_time_consumed_str() -> None:
    inputs = [ms for ms, _ in CASES]
    out = subprocess.run(
        [
            shutil.which("node") or "node",
            "--experimental-strip-types",
            "--no-warnings",
            "--input-type=module",
            "-e",
            "const m = await import(process.argv[1]);"
            "console.log(JSON.stringify(JSON.parse(process.argv[2]).map(m.time_consumed_str)))",
            UTILS.as_uri(),
            json.dumps(inputs),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    got = json.loads(out.stdout)
    assert got == [expected for _, expected in CASES]
