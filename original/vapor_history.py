"""수증기 그래프용 측정 이력(메모리 보관). CSV 파일은 [저장] 버튼을 눌렀을 때만 만든다.

측정값과 지난 스크롤 이력 전체를 이번 실행 동안 RAM에 보관한다.
이 모듈은 파일을 직접 열거나 만들지 않는다. 화면의 [저장] 버튼이
모든 측정값의 고정 스냅샷을 내보낸다.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from itertools import chain
import math


@dataclass(frozen=True)
class VaporSample:
    """측정 1회분: 경과시간(초), 589/1064nm 파워(mW)와 투과율(%), 당시 기준 파워."""
    elapsed: float
    raw589: float
    percent589: float
    raw1064: float
    percent1064: float
    reference589: float | None = None
    reference1064: float | None = None


class VaporHistory:
    """[지우기] 또는 프로그램 종료 전까지 모든 측정값을 보관한다.

    자동 디스크 저장 없이도 예전 측정값까지 스크롤해 볼 수 있어야 하므로 전체 이력을 유지한다.
    """

    def __init__(self) -> None:
        self.samples: list[VaporSample] = []
        self.times: list[float] = []
        self._last_elapsed = 0.0
        # 변경되지 않는 2048개 단위 묶음으로 보관해, CSV 저장 시 전체 샘플을
        # 복사하지 않고 묶음 수만큼만 처리하면 되도록 한다.
        self._sealed_export_chunks: list[tuple[VaporSample, ...]] = []
        self._active_export_chunk: list[VaporSample] = []

    def append(self, elapsed, raw589, percent589, raw1064, percent1064,
               *, reference589=None, reference1064=None) -> None:
        """측정값 1건을 추가한다. 값이 유한수가 아니거나 기준값이 음수면 ValueError.

        경과시간은 이전 값보다 줄어들지 않도록 보정한다.
        """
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
        """모든 측정 이력을 지운다."""
        self.samples.clear()
        self.times.clear()
        self._sealed_export_chunks.clear()
        self._active_export_chunk.clear()
        self._last_elapsed = 0.0

    def window(self, duration: float, start: float | None = None) -> tuple[float, float, float]:
        """그래프에 보여줄 시간 창 (시작, 끝, 전체 길이)을 계산한다. start가 없으면 최신 구간을 보여준다."""
        duration = max(0.001, duration)
        extent = max(duration, self._last_elapsed)
        start = max(0.0, extent - duration) if start is None else min(max(0.0, start), extent - duration)
        return start, start + duration, extent

    def export_samples(self):
        """[저장] 시점의 고정 스냅샷. 저장 뒤 기록이 이어지거나 지워져도 바뀌지 않는다.

        아직 덜 찬 마지막 묶음만 UI 스레드에서 복사하고,
        완성된 묶음들은 백그라운드 CSV 저장기가 순서대로 읽는다.
        """
        chunks = (*self._sealed_export_chunks, tuple(self._active_export_chunk))
        return chain.from_iterable(chunks)

    def points(self, laser: str, start: float, end: float, limit: int = 2000):
        """지정 레이저의 투과율을 [start, end] 구간 점 목록으로 돌려준다.

        구간 경계는 선형 보간으로 채우고, 점이 limit보다 많으면 구간별 최소/최대값을 남겨
        순간적인 튐(스파이크)이 사라지지 않게 줄인다.
        """
        field = {'laser589': 'percent589', 'laser1064': 'percent1064'}[laser]
        left, right = bisect_left(self.times, start), bisect_right(self.times, end)
        first = max(0, left - 1)
        last = min(len(self.samples), right + 1)
        selected = self.samples[first:last]
        if not selected:
            return []
        # 원래의 경계 보간과 스파이크 보존 축소 방식을 그대로 유지한다.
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
