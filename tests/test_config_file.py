"""Tests for YAML configuration file loading (`scalene run --config`)."""

import sys
from pathlib import Path
from typing import List, Optional

import pytest

from scalene.scalene_parseargs import ScaleneParseArgs


def _parse_with_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    yaml_text: str,
    extra_cli_args: Optional[List[str]] = None,
):
    cfg = tmp_path / "scalene.yaml"
    cfg.write_text(yaml_text, encoding="utf-8")
    argv = ["scalene", "run", "--config", str(cfg)]
    if extra_cli_args:
        argv.extend(extra_cli_args)
    argv.append("prog.py")
    monkeypatch.setattr(sys, "argv", argv)
    args, _left = ScaleneParseArgs.parse_args()
    return args


def test_config_applies_non_boolean_and_boolean_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    args = _parse_with_config(
        monkeypatch,
        tmp_path,
        """
outfile: custom.json
profile-only: mymod
profile-exclude: vendor
profile-interval: 10.5
cpu-percent-threshold: 5
cpu-sampling-rate: 0.05
allocation-sampling-window: 2097152
malloc-threshold: 250
program-path: /tmp/app
disable-jit: true
memory-leak-detector: false
stacks: false
profile-all: true
""",
    )
    assert args.outfile == "custom.json"
    assert args.profile_only == "mymod"
    assert args.profile_exclude == "vendor"
    assert args.profile_interval == 10.5
    assert args.cpu_percent_threshold == 5
    assert args.cpu_sampling_rate == 0.05
    assert args.allocation_sampling_window == 2097152
    assert args.malloc_threshold == 250
    assert args.program_path == "/tmp/app"
    assert args.disable_jit is True
    assert args.memory_leak_detector is False
    assert args.stacks is False
    assert args.profile_all is True


def test_cli_flags_override_config_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    args = _parse_with_config(
        monkeypatch,
        tmp_path,
        """
outfile: from-config.json
profile-only: from_config
cpu-sampling-rate: 0.05
allocation-sampling-window: 2097152
stacks: true
"on": true
""",
        extra_cli_args=[
            "--outfile",
            "from-cli.json",
            "--profile-only",
            "from_cli",
            "--cpu-sampling-rate",
            "0.02",
            "--no-stacks",
            "--off",
        ],
    )
    assert args.outfile == "from-cli.json"
    assert args.profile_only == "from_cli"
    assert args.cpu_sampling_rate == 0.02
    assert args.allocation_sampling_window == 2097152
    assert args.stacks is False
    assert args.off is True
    assert args.on is False
