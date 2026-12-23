"""Async code gets the same regions as the same code without `async` (#1182).

find_regions used to ignore `async def` and `async for`: a line in a
module-level coroutine was its own region (so the GUI offered no
optimization of the function), a line in an async method got the whole
class, and an `async for` loop was never a region.  find_outermost_loop
also didn't treat `async with` as a block like `with`.
"""

import pytest

from scalene.scalene_analysis import ScaleneAnalysis

SOURCES = {
    "module_coroutine": """\
async def total(items):
    result = 0
    async for item in items:
        result += item
    return result
""",
    "async_method": """\
class C:
    async def m(self, items):
        r = 0
        async for x in items:
            r += x
        return r
""",
    "async_with_in_loop": """\
async def f(items, lock):
    n = 0
    async for x in items:
        async with lock:
            n += x
            n *= 2
        n -= 1
    return n
""",
    "async_with_outside_loop": """\
async def h(lock):
    async with lock:
        a = 1
        b = 2
    return a + b
""",
    "nested_async_for": """\
async def g(rows):
    s = 0
    async for row in rows:
        async for v in row:
            s += v
    return s
""",
}


def sync_twin(src: str) -> str:
    return src.replace("async ", "")


@pytest.mark.parametrize("name", sorted(SOURCES))
@pytest.mark.parametrize("finder", ["find_regions", "find_outermost_loop"])
def test_async_regions_match_sync(name: str, finder: str) -> None:
    find = getattr(ScaleneAnalysis, finder)
    src = SOURCES[name]
    assert find(src) == find(sync_twin(src))


def test_issue_1182_example() -> None:
    regions = ScaleneAnalysis.find_regions(SOURCES["module_coroutine"])
    assert regions[2] == (1, 5)
    assert regions[4] == (3, 4)
