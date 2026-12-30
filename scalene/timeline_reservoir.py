import sys
from typing import Any, Dict, List, Sequence, Union

if sys.version_info >= (3, 11):
    from typing import Self
else:
    from typing_extensions import Self

# A point is a (time, value) pair (tuple or list); time is in nanoseconds.
Point = Sequence[Any]


class timeline_reservoir:
    """
    A bounded-size summary of a curve, given as (time, value) points.

    A uniform reservoir (`sorted_reservoir`) keeps a random subset of the
    points. That suits a set of events, but not a curve: peaks are easily
    missed, and a quiet phase (few points) all but disappears next to a busy
    one. Here, each time slice instead keeps its lowest, highest and last
    points. That is, the priority that decides what stays in a slice's
    reservoir is the value rather than a random number; the last point says
    what level the curve holds until the next one.

    The length of the run isn't known in advance, so slices start out short,
    and whenever there are too many, neighbors are merged in pairs, doubling
    the length of every slice. Slices are aligned at time 0, so merging two
    reservoirs gives the same lows and highs as if all points had been added
    to one of them, in any order.
    """

    POINTS_PER_SLICE = 3
    INITIAL_SLICE = 1 << 20  # about 1 ms

    def __init__(self: Self, k: int) -> None:
        """Initialize a reservoir that keeps at most k points."""
        # Two slices are the minimum: one on each side of time 0 never merge.
        assert k >= 2 * self.POINTS_PER_SLICE
        self.k = k
        self.max_slices = k // self.POINTS_PER_SLICE
        self.slice_length = self.INITIAL_SLICE
        # Slice number -> [lowest, highest, last]
        self.slices: Dict[int, List[Point]] = {}

    def append(self: Self, point: Point) -> None:
        """Add a point, keeping it if it is its slice's lowest, highest or last."""
        index = int(point[0] // self.slice_length)
        kept = self.slices.get(index)
        if kept is None:
            self.slices[index] = [point, point, point]
            while len(self.slices) > self.max_slices:
                self._double_slice_length()
            return
        value = point[1]
        if value < kept[0][1]:
            kept[0] = point
        elif value > kept[1][1]:
            kept[1] = point
        # Points merged from another process can be older than ones already here.
        if point[0] >= kept[2][0]:
            kept[2] = point

    def _double_slice_length(self: Self) -> None:
        """Merge neighboring slices in pairs."""
        self.slice_length *= 2
        merged: Dict[int, List[Point]] = {}
        for index in sorted(self.slices):
            later = self.slices[index]
            earlier = merged.get(index // 2)
            if earlier is None:
                merged[index // 2] = later
                continue
            if later[0][1] < earlier[0][1]:
                earlier[0] = later[0]
            if later[1][1] > earlier[1][1]:
                earlier[1] = later[1]
            earlier[2] = later[2]
        self.slices = merged

    def __len__(self: Self) -> int:
        """Return the number of points currently in the reservoir."""
        return len(self.reservoir)

    def __iadd__(self: Self, other: "Union[timeline_reservoir, List[Any]]") -> Self:
        """Merge another reservoir or list of points into this one."""
        points = other.reservoir if isinstance(other, timeline_reservoir) else other
        for point in points:
            self.append(point)
        return self

    @property
    def reservoir(self: Self) -> List[Any]:
        """Returns the points kept, in order of time."""
        points: List[Any] = []
        # Snapshot the slices: a signal handler may be adding points.
        for _, (lowest, highest, last) in sorted(self.slices.items()):
            kept = [lowest]
            if highest is not lowest:
                kept.append(highest)
            if last is not lowest and last is not highest:
                kept.append(last)
            # The sort is stable, so `last` stays last if times are equal.
            kept.sort(key=lambda p: p[0])
            points += kept
        return points


def highest_per_slice(points: List[Any], n: int) -> List[float]:
    """Divide the time the points span into n equal slices, and return the
    highest value in each. A slice with no points holds the previous value."""
    if not points:
        return []
    start = points[0][0]
    span = points[-1][0] - start
    if span <= 0:
        return [max(p[1] for p in points)]
    highest: List[Any] = [None] * n
    current = points[0][1]
    slice_index = 0
    for time, value in points:
        index = min(int((time - start) * n // span), n - 1)
        while slice_index < index:
            # The value the curve ends a slice with is where the next one starts.
            slice_index += 1
            highest[slice_index] = current
        if highest[index] is None or value > highest[index]:
            highest[index] = value
        current = value
    return highest
