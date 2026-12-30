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


@pytest.mark.parametrize(
    "yaml_text,cli_args,attr,expected",
    [
        ("stacks: false", ["--stacks"], "stacks", True),
        (
            "memory-leak-detector: false",
            ["--memory-leak-detector"],
            "memory_leak_detector",
            True,
        ),
        (
            "cpu-sampling-rate: 0.05",
            ["--cpu-sampling-rate", "0.01"],
            "cpu_sampling_rate",
            0.01,
        ),
        (
            "cpu-percent-threshold: 5",
            ["--cpu-percent-threshold=1"],
            "cpu_percent_threshold",
            1,
        ),
        (
            "outfile: my.json",
            ["-o", "scalene-profile.json"],
            "outfile",
            "scalene-profile.json",
        ),
        ("memory: true", ["--cpu-only"], "memory", False),
        ("gpu: true", ["--cpu-only"], "gpu", False),
    ],
)
def test_cli_wins_over_config_even_at_default_value(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    yaml_text: str,
    cli_args: List[str],
    attr: str,
    expected: object,
) -> None:
    args = _parse_with_config(monkeypatch, tmp_path, yaml_text, extra_cli_args=cli_args)
    assert getattr(args, attr) == expected


@pytest.mark.parametrize("key", ["on", "off"])
@pytest.mark.parametrize("quote", ["", '"'])
def test_on_and_off_keys(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    key: str,
    quote: str,
) -> None:
    """YAML reads an unquoted `on` or `off` as a boolean, even as a key."""
    args = _parse_with_config(monkeypatch, tmp_path, f"{quote}{key}{quote}: true")
    assert (args.on, args.off) == (key == "on", key == "off")
    assert "unknown config option" not in capsys.readouterr().err


def test_other_boolean_keys_are_unknown_options(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    args = _parse_with_config(monkeypatch, tmp_path, "no: true\nstacks: off")
    assert args.off is False
    assert args.stacks is False  # values are still booleans
    assert "unknown config option 'no'" in capsys.readouterr().err


@pytest.mark.parametrize(
    "yaml_text,expected",
    [
        ("gpu: false", (True, False, True)),
        ("memory: false", (True, True, False)),
        ("gpu: false\nmemory: false", (True, False, False)),
        ("gpu: true", (True, True, False)),
        ("memory: true", (True, False, True)),
    ],
)
def test_config_can_disable_gpu_and_memory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    yaml_text: str,
    expected: tuple,
) -> None:
    args = _parse_with_config(monkeypatch, tmp_path, yaml_text)
    assert (args.cpu, args.gpu, args.memory) == expected
