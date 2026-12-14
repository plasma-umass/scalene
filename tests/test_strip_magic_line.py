"""Regression tests for ScaleneAnalysis.strip_magic_line."""

from unittest.mock import patch

from scalene.scalene_analysis import ScaleneAnalysis


def test_strip_magic_line_noop_outside_ipython() -> None:
    """Outside IPython (get_ipython() is None), source code must not be modified."""
    source = "x = (\n    a\n    %b\n)\n"
    with patch("IPython.get_ipython", return_value=None):
        assert ScaleneAnalysis.strip_magic_line(source) == source
        # Verify downstream AST analysis does not fail with SyntaxError
        regions = ScaleneAnalysis.find_regions(source)
        assert 1 in regions


def test_strip_magic_line_strips_magics_inside_ipython() -> None:
    """Inside an active IPython session, line and cell magics are commented out."""
    source = "%%scalene\n%timeit x = 1\ny = 2\n"
    with patch("IPython.get_ipython", return_value=object()):
        stripped = ScaleneAnalysis.strip_magic_line(source)
    assert stripped == "# scalene\n# timeit x = 1\ny = 2\n"
