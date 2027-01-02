"""Scalene must read source files with the encoding that Python uses."""

import codecs
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict

import pytest

from scalene.scalene_json import ScaleneJSON
from scalene.scalene_statistics import Filename, LineNumber, ScaleneStatistics

LATIN_1_SOURCE = '# -*- coding: latin-1 -*-\nprint(ascii("é"))\n'.encode("latin-1")


def _profiled_files(tmp_path: Path, path: Path) -> Dict[str, Any]:
    """Return the files in the profile after one CPU sample in the given file."""
    fname = Filename(str(path))
    stats = ScaleneStatistics()
    stats.cpu_stats.cpu_samples_python[fname][LineNumber(1)] = 1.0
    stats.cpu_stats.cpu_samples[fname] = 1.0
    stats.cpu_stats.total_cpu_samples = 1.0
    stats.elapsed_time = 1.0
    result = ScaleneJSON().output_profiles(
        fname,
        stats,
        0,
        lambda f, l: True,
        tmp_path / "no-children",
        fname,
        fname,
        [],
        profile_memory=False,
    )
    return result["files"]


def test_run_latin_1_program(tmp_path: Path) -> None:
    script = tmp_path / "prog.py"
    script.write_bytes(LATIN_1_SOURCE)
    result = subprocess.run(
        [sys.executable, "-m", "scalene", "run", "--cpu-only", str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert r"'\xe9'" in result.stdout, result.stderr


@pytest.mark.parametrize(
    "source",
    [LATIN_1_SOURCE, codecs.BOM_UTF8 + 'print(ascii("é"))\n'.encode()],
    ids=["latin-1", "utf-8 with BOM"],
)
def test_profile_includes_source(tmp_path: Path, source: bytes) -> None:
    prog = tmp_path / "prog.py"
    prog.write_bytes(source)
    (profiled,) = _profiled_files(tmp_path, prog).values()
    assert profiled["lines"][-1]["line"] == 'print(ascii("é"))\n'


def test_profile_skips_file_that_cannot_be_decoded(tmp_path: Path) -> None:
    html = tmp_path / "page.html"
    html.write_bytes("<p>é</p>\n".encode("latin-1"))
    assert _profiled_files(tmp_path, html) == {}
