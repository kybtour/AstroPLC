"""In-memory vapor graph history, written to CSV only by the Save button.

Measurements and complete past scroll history remain in RAM for the current
session. This module never opens or creates files. The UI's explicit Save button
exports a stable snapshot of every measurement.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from itertools import chain
import math


@dataclass(frozen=True)
class VaporSample:
    elapsed: float
    raw589: float
    percent589: float
    raw1064: float
    percent1064: float
    reference589: float | None = None
    reference1064: float | None = None


class VaporHistory:
    """Preserve all measured samples until Clear or program shutdown.

    Full-history retention is necessary because the user requires no automatic
    disk writes AND the ability to scroll back to any earlier reading.
    """

    def __init__(self) -> None:
        self.samples: list[VaporSample] = []
        self.times: list[float] = []
        self._last_elapsed = 0.0
        # Immutable 2048-sample chunks allow O(chunks) snapshot on the UI
        # instead of copying every sample when the user clicks CSV Save.
        self._sealed_export_chunks: list[tuple[VaporSample, ...]] = []
        self._active_export_chunk: list[VaporSample] = []

    def append(self, elapsed, raw589, percent589, raw1064, percent1064,
               *, reference589=None, reference1064=None) -> None:
        values = [float(v) for v in (elapsed, raw589, percent589, raw1064, percent1064)]
        if not all(math.isfinite(value) for value in values):
            raise ValueError('Measurement values must be finite')
        references = []
        for reference in (reference589, reference1064):
            if reference is None:
                references.append(None)
            else:
                value = float(reference)
                if not math.isfinite(value) or value < 0:
                    raise ValueError('Power meter references must be finite and nonnegative')
                references.append(value)
        values[0] = max(0.0, self._last_elapsed, values[0])
        sample = VaporSample(*values, *references)
        self.samples.append(sample)
        self.times.append(sample.elapsed)
        self._active_export_chunk.append(sample)
        if len(self._active_export_chunk) >= 2048:
            self._sealed_export_chunks.append(tuple(self._active_export_chunk))
            self._active_export_chunk = []
        self._last_elapsed = sample.elapsed

    def clear(self) -> None:
        self.samples.clear()
        self.times.clear()
        self._sealed_export_chunks.clear()
        self._active_export_chunk.clear()
        self._last_elapsed = 0.0

    def window(self, duration: float, start: float | None = None) -> tuple[float, float, float]:
        duration = max(0.001, duration)
        extent = max(duration, self._last_elapsed)
        start = max(0.0, extent - duration) if start is None else min(max(0.0, start), extent - duration)
        return start, start + duration, extent

    def export_samples(self):
        """Stable snapshot after Save, even if subsequent recording/Clear occurs.

        Only the small unfinished chunk is copied on the UI thread.
        The background CSV writer streams all completed chunks in order.
        """
        chunks = (*self._sealed_export_chunks, tuple(self._active_export_chunk))
        return chain.from_iterable(chunks)

    def points(self, laser: str, start: float, end: float, limit: int = 2000):
        field = {'laser589': 'percent589', 'laser1064': 'percent1064'}[laser]
        left, right = bisect_left(self.times, start), bisect_right(self.times, end)
        first = max(0, left - 1)
        last = min(len(self.samples), right + 1)
        selected = self.samples[first:last]
        if not selected:
            return []
        # Keep the original boundary/interpolation and spike-preserving reduction.
        ordered = []
        for sample in selected:
            if ordered and sample is ordered[-1]:
                continue
            ordered.append(sample)
        previous = None
        selected_points = []
        following = None
        for sample in ordered:
            point = (sample.elapsed, getattr(sample, field))
            if sample.elapsed < start:
                previous = point
            elif sample.elapsed <= end:
                selected_points.append(point)
            elif following is None:
                following = point
                break
        if previous is not None and selected_points and selected_points[0][0] > start:
            a, b = previous, selected_points[0]
            if b[0] > a[0]:
                selected_points.insert(0, (start, a[1] + (b[1]-a[1]) * (start-a[0]) / (b[0]-a[0])))
        elif previous is not None and not selected_points and following is not None:
            a, b = previous, following
            if b[0] > a[0]:
                interp = lambda x: a[1] + (b[1]-a[1]) * (x-a[0]) / (b[0]-a[0])
                selected_points = [(start, interp(start)), (end, interp(end))]
        if following is not None and selected_points and selected_points[-1][0] < end:
            a, b = selected_points[-1], following
            if b[0] > a[0]:
                selected_points.append((end, a[1] + (b[1]-a[1]) * (end-a[0]) / (b[0]-a[0])))
        if len(selected_points) <= limit:
            return selected_points
        stride = math.ceil(len(selected_points) / max(1, (limit - 2) // 2))
        reduced = [selected_points[0]]
        for offset in range(0, len(selected_points), stride):
            bucket = selected_points[offset:offset + stride]
            indices = sorted({min(range(len(bucket)), key=lambda i: bucket[i][1]),
                              max(range(len(bucket)), key=lambda i: bucket[i][1])})
            reduced.extend(bucket[i] for i in indices)
        reduced.append(selected_points[-1])
        return reduced
