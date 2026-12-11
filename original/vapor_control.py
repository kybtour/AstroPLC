from dataclasses import dataclass
import math


@dataclass(frozen=True)
class VaporControlConfig:
    interval_sec: float = 10.0
    tolerance_percent: float = 1.5  # optical percent points
    # Optical-error bands and aggregate FOG duty changes in percentage points.
    step_small_error_percent: float = 2.0
    step_medium_error_percent: float = 4.0
    step_large_error_percent: float = 7.0
    step_small_duty_percent: float = 0.2
    step_medium_duty_percent: float = 0.5
    step_large_duty_percent: float = 0.8
    step_far_duty_percent: float = 1.2
    observe_after_change_sec: float = 10.0
    # If transmission is ALREADY moving toward target faster than this,
    # avoid adding more fog (above target) or removing more (below target).
    moving_toward_target_rate_percent_per_sec: float = 0.12
    min_percent: float = 0.0
    max_percent: float = 100.0


class VaporControl:
    """Calculate FOG duty commands; no equipment I/O takes place here."""

    def __init__(self, config=None):
        self.config = config or VaporControlConfig()
        self.reset()

    def reset(self):
        self._last_target = None
        self._last_fog_ids = None
        self._last_commanded_fog = None
        self._last_window_mean = None
        self._observe_remaining_sec = 0.0
        self._step_state = '초기 대기'
        self._step_reason = ''
        self._step_rate = 0.0
        self._step_change = 0.0
        self._step_requested = 0.0
        # Legacy diagnostics exposed by the UI: always disabled in step mode.
        self._near_lead_projected = None
        self._near_lead_rate = 0.0
        self._near_lead_action = ''
        self._fog_model_forecast = None
        self._fog_model_delta = 0.0

    @staticmethod
    def _finite(value, name):
        try:
            result = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f'{name}: 숫자가 아닙니다.') from exc
        if not math.isfinite(result):
            raise ValueError(f'{name}: 유효하지 않은 값입니다.')
        return result

    @staticmethod
    def _clamp(value, low, high):
        return max(low, min(high, value))

    def _step_size(self, abs_error):
        cfg = self.config
        if abs_error <= cfg.tolerance_percent:
            return 0.0
        if abs_error <= cfg.step_small_error_percent:
            return cfg.step_small_duty_percent
        if abs_error <= cfg.step_medium_error_percent:
            return cfg.step_medium_duty_percent
        if abs_error <= cfg.step_large_error_percent:
            return cfg.step_large_duty_percent
        return cfg.step_far_duty_percent

    def _allocate(self, fog, duty_change):
        """Distribute an aggregate +/-0.1%-quantized step across ON FOGs.

        Never change an OFF FOG or create a larger aggregate change by
        separately rounding each channel. Preserve manual duty imbalance.
        """
        cfg = self.config
        values = {no: round(percent * 10) for no, percent in fog.items()}
        lo, hi = math.ceil(cfg.min_percent * 10), math.floor(cfg.max_percent * 10)
        ticks = round(abs(duty_change) * 10)
        sign = 1 if duty_change >= 0 else -1
        moved = {no: 0 for no in fog}
        for _ in range(ticks):
            choices = [no for no in values if lo <= values[no] + sign <= hi]
            if not choices:
                break
            chosen = min(choices, key=lambda no: (
                abs(moved[no]), values[no] if sign > 0 else -values[no], no,
            ))
            values[chosen] += sign
            moved[chosen] += sign
        return {no: value / 10.0 for no, value in values.items()}

    def calculate(self, *, target, measured, fog_percent, elapsed_sec=None,
                  laser=None):
        """Return (new active-FOG duties, actual transmittance error).

        Called once after a full 10-second feedback sample window. ``laser``
        is kept for the existing caller; both laser channels use the same
        simple step algorithm, selected by the surrounding UI's ON logic.
        """
        cfg = self.config
        target = self._finite(target, '설정 투과율')
        measured = self._finite(measured, '실측 투과율')
        if not 0.0 <= target <= 100.0:
            raise ValueError('설정 투과율은 0~100%여야 합니다.')
        if not 0.0 < measured <= 200.0:
            raise ValueError('실측 투과율이 유효하지 않습니다. 레이저/기준값을 확인하세요.')
        if not fog_percent:
            raise ValueError('자동제어할 ON 상태 FOG가 없습니다.')
        fog = {int(no): self._finite(val, f'FOG {no} 출력')
               for no, val in fog_percent.items()}
        for no, val in fog.items():
            if no not in (1, 2, 3) or not cfg.min_percent <= val <= cfg.max_percent:
                raise ValueError('FOG 번호 또는 설정값이 올바르지 않습니다.')
        dt = (cfg.interval_sec if elapsed_sec is None
              else self._finite(elapsed_sec, '제어 주기'))
        if dt <= 0.0:
            raise ValueError('제어 주기는 0초보다 커야 합니다.')
        # Controller is polled every 10s; cap anomalously long time gaps so a
        # GUI stall cannot falsely count an entire observation as completed.
        dt = min(dt, cfg.interval_sec * 2.0)
        error = measured - target  # positive => MORE FOG => transmission lower
        fog_ids = tuple(sorted(fog))
        changed_external = (self._last_commanded_fog is not None and
                            (set(fog) != set(self._last_commanded_fog) or
                             any(abs(fog[no] - self._last_commanded_fog[no]) > 0.11
                                 for no in fog if no in self._last_commanded_fog)))
        reanchor = (self._last_target != target or self._last_fog_ids != fog_ids
                    or changed_external)
        previous_mean = None if reanchor else self._last_window_mean
        self._step_rate = (0.0 if previous_mean is None else
                           (measured - previous_mean) / dt)
        self._last_window_mean = measured
        self._last_target = target
        self._last_fog_ids = fog_ids
        self._step_change = 0.0
        self._step_requested = 0.0
        if reanchor:
            # A manual setpoint edit, laser/FOG selection change, or new PID
            # run restarts observation instead of trusting old commands.
            self._observe_remaining_sec = 0.0
        elif self._observe_remaining_sec > 0.0:
            self._observe_remaining_sec = max(0.0, self._observe_remaining_sec - dt)

        # A change is applied to the NEXT PWM period. We don't alter duty in
        # the deadband, regardless of prediction or trend.
        step = self._step_size(abs(error))
        if step == 0.0:
            self._step_state = '목표 범위 유지'
            self._step_reason = f'목표 오차 +/-{cfg.tolerance_percent:g}%p 이내'
        elif self._observe_remaining_sec > 1e-6:
            self._step_state = '반응 관찰 중'
            self._step_reason = f'직전 출력 변경 후 {cfg.observe_after_change_sec:g}초 대기'
        elif (previous_mean is not None and
              error * self._step_rate < 0.0 and
              abs(self._step_rate) >= cfg.moving_toward_target_rate_percent_per_sec):
            # Opposite signs => measurement is moving toward the target.
            # Avoid an additional same-direction command while it is moving.
            self._step_state = '추세 관찰 중'
            self._step_reason = '이미 목표 방향으로 빠르게 이동 중'
        else:
            self._step_requested = step if error > 0 else -step
            new_fog = self._allocate(fog, self._step_requested)
            self._step_change = round((sum(new_fog.values()) - sum(fog.values())) * 10) / 10
            if abs(self._step_change) >= 0.05:
                self._step_state = '단계 조절'
                self._step_reason = '오차 크기에 비례한 FOG 합계 조절'
                self._observe_remaining_sec = cfg.observe_after_change_sec
                self._last_commanded_fog = dict(new_fog)
                return new_fog, error
            self._step_state = '출력 한계 유지'
            self._step_reason = 'FOG 0~100% 제한으로 추가 조절 불가'

        self._last_commanded_fog = dict(fog)
        return fog, error
