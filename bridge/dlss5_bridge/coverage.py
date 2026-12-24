"""Interval bookkeeping for which parts of a video have been rendered."""

from __future__ import annotations

from typing import List, Optional, Tuple

Interval = Tuple[float, float]

# Gaps smaller than this are treated as covered: segment boundaries are frame
# aligned but come from different clips, so they rarely meet exactly.
SLACK = 0.25


class Coverage:
    def __init__(self) -> None:
        self.intervals: List[Interval] = []

    def add(self, start: float, end: float) -> None:
        if end <= start:
            return
        merged: List[Interval] = []
        for s, e in sorted(self.intervals + [(start, end)]):
            if merged and s <= merged[-1][1] + SLACK:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e))
            else:
                merged.append((s, e))
        self.intervals = merged

    def covers(self, t: float) -> bool:
        return any(s - SLACK <= t < e for s, e in self.intervals)

    def covered_until(self, t: float) -> float:
        """End of the covered run containing t, or t itself when uncovered."""
        for s, e in self.intervals:
            if s - SLACK <= t < e:
                return e
        return t

    def next_gap(self, t: float, duration: float) -> Optional[float]:
        """First uncovered time at or after t, or None when [t, duration) is covered."""
        point = self.covered_until(t)
        return None if point >= duration - SLACK else point

    def next_start_after(self, t: float) -> Optional[float]:
        starts = [s for s, _ in self.intervals if s > t + SLACK]
        return min(starts) if starts else None

    def to_json(self) -> list:
        return [[round(s, 3), round(e, 3)] for s, e in self.intervals]


def plan_target(coverage: Coverage, playhead: float, duration: float, window: float,
                ahead_limit: float) -> Optional[Interval]:
    """The next span to render: from the first gap at/after the playhead, up to
    one window long, stopping where existing coverage resumes."""
    gap = coverage.next_gap(playhead, duration)
    if gap is None or gap - playhead > ahead_limit:
        return None
    end = min(duration, gap + window)
    resume = coverage.next_start_after(gap)
    if resume is not None:
        end = min(end, resume + 1.0)  # small overlap so the seam has no hole
    if end - gap < 0.5:
        end = min(duration, gap + 0.5)
    return (gap, end)
