"""A person's tally against a camera's counts (ADR-0030, experimental). Pure functions; all times are seconds since the
check began.

A tap says that one passed, an event that the camera counted one. They are paired in order of time, each at most once.
Every tap has the same window, so the earliest event that fits is always a right choice, and no other way of pairing
gives more pairs. The result is about one place and one time: it is no property of the camera."""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from math import ceil, floor, sqrt

RULE_VERSION = 1  # results by different rules cannot be compared: raise it with any change to what is below
# An event fits a tap if it is stamped from this long before the tap to this long after it: the tracker reports an entry
# only after about 1.8 s of sightings (`Tracker.min_span_s`), and a person taps a little late.
BEFORE_S, AFTER_S = 5.0, 10.0
CLOSE_S = BEFORE_S + AFTER_S  # taps closer than this share a part of their windows
RANGE_FROM = 10  # judged passes; with fewer, a range is so wide that it says nothing


@dataclass(frozen=True)
class Tally:
    """`hits` and `misses` are the judged passes, `false` the counts without a pass, `not_judged` the passes of which it
    is not known that the camera was watching, `close` those with another one less than `CLOSE_S` away."""
    passes: int
    hits: int
    misses: int
    false: int
    not_judged: int
    close: int


def match(taps: Sequence[float], events: Sequence[float]) -> dict[int, int]:
    """Which event belongs to which tap, by their places in the two lists, which are in order of time."""
    pairs, i, j = {}, 0, 0
    while i < len(taps) and j < len(events):
        late = events[j] - taps[i]
        if late < -BEFORE_S:
            j += 1
        elif late > AFTER_S:
            i += 1
        else:
            pairs[i] = j
            i, j = i + 1, j + 1
    return pairs


def judge(taps: Iterable[float], events: Iterable[float], length: float,
          unwatched: Sequence[tuple[float, float]] = ()) -> Tally:
    """`length`: of the check. `unwatched`: the stretches (from, to) in which the camera is not known to have watched.

    A pass whose window touches such a stretch is not judged, hit or miss: to drop only the misses would flatter the
    camera. A count without a pass is false only if the whole time in which its pass could have been tapped lies in the
    check and was watched; else the person was not yet, or no longer, tallying."""
    taps, events = sorted(taps), sorted(events)
    pairs = match(taps, events)
    used = set(pairs.values())

    def watched(start: float, end: float) -> bool:
        return not any(a < end and b > start for a, b in unwatched)

    judged = [watched(t - BEFORE_S, t + AFTER_S) for t in taps]
    hits = sum(judged[i] for i in pairs)
    alone = [e - AFTER_S for j, e in enumerate(events) if j not in used]
    false = sum(first >= 0 and first + CLOSE_S <= length and watched(first, first + CLOSE_S) for first in alone)
    close = {i for i in range(1, len(taps)) if taps[i] - taps[i - 1] < CLOSE_S}
    return Tally(len(taps), hits, sum(judged) - hits, false, judged.count(False), len(close | {i - 1 for i in close}))


def wilson(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """The 95 % range (Wilson) of the share that `k` of `n` stands for, if the passes are independent."""
    z2 = z * z
    middle = (k + z2 / 2) / (n + z2)
    half = z * sqrt(k * (n - k) / n + z2 / 4) / (n + z2)
    return max(0.0, middle - half), min(1.0, middle + half)


def of_hundred(k: int, n: int) -> tuple[int, int] | None:
    """The same as whole passes of 100, rounded outwards; None below `RANGE_FROM`."""
    if n < RANGE_FROM:
        return None
    low, high = wilson(k, n)
    return floor(low * 100), ceil(high * 100)
