"""수증기(FOG) 투과율 자동제어 계산기. 장비 입출력은 하지 않고 다음 FOG 듀티만 계산한다.

10초 평균 투과율과 목표값의 오차 크기에 따라 FOG 합계 듀티를 0.2~1.2%p씩 단계 조절한다.
오차 = 실측 - 목표. 양수면 투과율이 높으니 FOG를 늘리고, 음수면 줄인다.
변경 뒤에는 10초 관찰하고, 이미 목표 쪽으로 빠르게 움직이면 추가 조절을 하지 않는다.
26.12.11 수정: 시작 시 응답 확인 전 증가 제한(와인드업 방지), 안정화 시 FOG2 초기값 학습.
"""

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class VaporControlConfig:
    """수증기 자동제어 설정값. 단위는 모두 %(투과율 %p 또는 듀티 %p)와 초."""
    interval_sec: float = 10.0
    tolerance_percent: float = 1.5  # 투과율 %p
    # 투과율 오차 구간(%p)과 그에 대응하는 FOG 합계 듀티 변경량(%p).
    step_small_error_percent: float = 2.0
    step_medium_error_percent: float = 4.0
    step_large_error_percent: float = 7.0
    step_small_duty_percent: float = 0.2
    step_medium_duty_percent: float = 0.5
    step_large_duty_percent: float = 0.8
    step_far_duty_percent: float = 1.2
    observe_after_change_sec: float = 10.0
    # 투과율이 *이미* 이 속도 이상으로 목표 쪽으로 움직이고 있으면,
    # FOG를 더 늘리거나(목표보다 높을 때) 더 줄이지(낮을 때) 않는다.
    moving_toward_target_rate_percent_per_sec: float = 0.12
    min_percent: float = 0.0
    max_percent: float = 100.0
    ##### 수정 26.12.11 ###
    # --- 시작(워밍업) 보호: 안개가 아직 광경로에 도달하지 않은 상태 ---
    # 시작 시 투과율이 이 값 이상이면 "FOG 효과가 아직 없음"으로 본다.
    no_fog_effect_level_percent: float = 98.0
    # 시작 평균 대비 이만큼(%p) 떨어지면 FOG 응답이 확인된 것으로 본다.
    response_drop_percent: float = 1.0
    # 응답 확인 전에는 증가 제어를 보류한다(초기 듀티 유지). 이 시간이 지나면
    # 한도 내에서만 증가를 허용한다.
    unconfirmed_hold_sec: float = 90.0
    # 응답 확인 전 허용되는 FOG 합계 누적 증가량(%p). hold 시간이 지날 때마다
    # 같은 양씩 한도가 추가된다(초기값이 매우 낮은 경우의 안전장치).
    max_unconfirmed_increase_percent: float = 3.0
    # 응답이 처음 확인된 뒤, 이미 보낸 안개가 도달·안정되도록 증가를 보류하는 시간.
    response_settle_sec: float = 30.0
    ##### 수정 26.12.11 끝 ###
    ##### 수정 26.12.11 ###
    # --- 초기값 자동 학습 ---
    # 연속 N개의 제어 구간(10초)이 모두 목표 범위 안이고 듀티 변경이 없으면 '안정화'로 본다.
    learn_stable_windows: int = 9
    ##### 수정 26.12.11 끝 ###
    ##### 수정 26.12.12 ###
    # 안정 상태가 계속되면 이 간격(초)마다 초기값을 다시 학습·저장한다(기존: Start당 1회).
    learn_update_interval_sec: float = 180.0
    # --- FOG3 부스트 시작(화면 Start, v4.0. FOG1은 기구물에 막혀 사용 안 함) ---
    # 시작 듀티 = 하한 + (FOG2 초기값 x boost_duty_ratio - 하한) x min(1, (100-목표)/boost_full_gap_percent)
    # 즉 목표투과율이 높을수록(필요한 안개가 적을수록) 부스트를 약하게 한다.
    boost_full_gap_percent: float = 30.0
    # 1초 샘플(5개 평균)의 예측 투과율이 목표 + 이 값(%p) 이하가 되면 FOG3을 끈다.
    boost_off_margin_percent: float = 5.0
    # 목표+여유값 위 이 범위(%p) 안에 들어오면 FOG3을 하한까지 비례로 줄인다. 그 밖에서는 시작 듀티 유지.
    boost_prop_band_percent: float = 5.0
    # 비례로 줄일 때의 하한 듀티(%). 12/12 로그 분석상 FOG는 약 12% 이하에서 안개가 거의 안 나온다.
    boost_duty_floor_percent: float = 12.0
    # FOG2 초기값에 곱하는 부스트 비율.
    boost_duty_ratio: float = 1.0
    # 하강 속도로 이 시간(초) 뒤를 예측해 FOG3을 미리 끈다(이미 뿌린 안개 보정).
    # v4.0: FOG1/FOG3 정정 후 다시 맞춘 모델(지연 약 5초, 시정수 약 45초)에서는 예측 없이(0초)
    # 5개 평균만 쓰는 쪽이 도달이 빨라 0으로 둔다.
    boost_predict_sec: float = 0.0
    # 정체 판정: 부스트 boost_stall_min_sec 이후, boost_stall_window_sec 동안 하강량이
    # boost_stall_drop_percent 미만이면 FOG2 초기값 부족으로 보고 일반 제어로 넘긴다.
    boost_stall_min_sec: float = 90.0
    boost_stall_window_sec: float = 30.0
    boost_stall_drop_percent: float = 2.0
    # 부스트 최대 시간(초). 이 시간이 지나면 투과율과 관계없이 FOG3을 끄고 일반 제어로 넘어간다.
    boost_max_sec: float = 300.0
    # 부스트 종료 후 FOG2 초기값을 유지하고 단계제어를 쉬는 시간(초). v4.0: 60 → 30초.
    # 12/12 로그: 종료 직후 오버슈트 구간에서 FOG2를 줄였다가 반등 때 다시 올리며 늦게 수렴함.
    boost_settle_sec: float = 30.0
    # 안정 대기 20초 이후에도 목표+여유값보다 높고 10초 하강량이 이 값(%p) 미만이면 바로 일반 제어로 넘긴다.
    boost_settle_exit_drop_percent: float = 0.5
    ##### 수정 26.12.12 끝 ###


class VaporControl:
    """FOG 듀티 명령을 계산한다. 여기서는 장비 입출력을 하지 않는다."""

    def __init__(self, config=None):
        """설정을 받아(없으면 기본값) 상태를 초기화한다."""
        self.config = config or VaporControlConfig()
        self.reset()

    def reset(self):
        """제어 상태를 모두 초기화한다(새 Start 또는 목표 변경 시)."""
        self._last_target = None
        self._last_fog_ids = None
        self._last_commanded_fog = None
        self._last_window_mean = None
        self._observe_remaining_sec = 0.0
        ##### 수정 26.12.11 ###
        # 시작 앵커: 초기 듀티/기준 투과율/응답 확인 여부 (와인드업 방지용)
        self._anchor_fog_sum = None
        self._anchor_baseline = None
        self._anchor_elapsed = 0.0
        self._response_confirmed = True
        self._settle_remaining_sec = 0.0
        ##### 수정 26.12.11 끝 ###
        ##### 수정 26.12.11 ###
        # 안정화 감지 및 초기값 학습 결과
        self._stable_windows = 0
        self._stable_target = None
        self._learned_initial = None
        ##### 수정 26.12.11 끝 ###
        ##### 수정 26.12.12 ###
        # 제어 경과시간(초)과 목표별 마지막 학습 시각. 같은 목표는 learn_update_interval_sec마다 재학습.
        self._learn_clock = 0.0
        self._learned_at = {}
        ##### 수정 26.12.12 끝 ###
        self._step_state = '초기 대기'
        self._step_reason = ''
        self._step_rate = 0.0
        self._step_change = 0.0
        self._step_requested = 0.0
        # UI가 표시하는 예전 진단값. 단계 제어 방식에서는 항상 비활성.
        self._near_lead_projected = None
        self._near_lead_rate = 0.0
        self._near_lead_action = ''
        self._fog_model_forecast = None
        self._fog_model_delta = 0.0

    @staticmethod
    def _finite(value, name):
        """숫자로 바꾸고 유한수인지 검사한다. 아니면 ValueError."""
        try:
            result = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f'{name}: 숫자가 아닙니다.') from exc
        if not math.isfinite(result):
            raise ValueError(f'{name}: 유효하지 않은 값입니다.')
        return result

    @staticmethod
    def _clamp(value, low, high):
        """value를 [low, high] 범위로 자른다."""
        return max(low, min(high, value))

    def _step_size(self, abs_error):
        """오차 절대값(%p)에 따른 FOG 합계 듀티 변경량(%p). 허용 오차 이내면 0."""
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
        """FOG 합계 변경량(0.1% 단위)을 ON 상태인 FOG들에 나눠 배분한다.

        OFF인 FOG는 건드리지 않고, 채널별 반올림 때문에 합계 변경량이 커지지 않게 한다.
        수동으로 맞춰 둔 FOG 간 듀티 차이는 유지한다(0.1%씩 덜 움직인 FOG부터 배분).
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

    ##### 수정 26.12.11 ###
    def pop_learned_initial(self):
        """안정화되어 새로 학습된 (목표투과율, FOG2 듀티)를 한 번만 돌려준다."""
        result, self._learned_initial = self._learned_initial, None
        return result

    def _track_stability(self, target, fog, new_fog, error, dt=None):
        """목표 범위 내 + 듀티 변경 없음이 연속되면 안정화로 판단한다(FOG2 단독 운전만).

        26.12.12: 안정 상태가 계속되면 learn_update_interval_sec(3분)마다 다시 학습한다.
        """
        cfg = self.config
        ##### 수정 26.12.12 ###
        if dt is None or not math.isfinite(dt) or dt <= 0.0:
            dt = cfg.interval_sec
        self._learn_clock += min(dt, cfg.interval_sec * 2.0)  # calculate와 같은 상한
        ##### 수정 26.12.12 끝 ###
        changed = (set(new_fog) != set(fog) or
                   any(abs(new_fog[no] - fog[no]) >= 0.05 for no in fog))
        usable = (set(fog) == {2} and self._response_confirmed and not changed
                  and abs(error) <= cfg.tolerance_percent and target < 100.0)
        if self._stable_target != target:
            self._stable_target = target
            self._stable_windows = 0
        self._stable_windows = self._stable_windows + 1 if usable else 0
        ##### 수정 26.12.12 ###
        last = self._learned_at.get(target)
        due = last is None or self._learn_clock - last >= cfg.learn_update_interval_sec - 1e-6
        if self._stable_windows >= cfg.learn_stable_windows and due:
            self._learned_at[target] = self._learn_clock  # 다음 학습은 3분 뒤부터
            self._learned_initial = (target, fog[2])
        ##### 수정 26.12.12 끝 ###

    def calculate(self, *, target, measured, fog_percent, elapsed_sec=None,
                  laser=None):
        """한 제어 주기(10초)마다 호출: 새 FOG 듀티와 오차를 계산하고, 안정화 여부를 추적한다.

        반환: (새 FOG 듀티 사전, 투과율 오차 %p).
        """
        new_fog, error = self._calculate_step(
            target=target, measured=measured, fog_percent=fog_percent,
            elapsed_sec=elapsed_sec, laser=laser)
        fog = {int(no): float(val) for no, val in fog_percent.items()}
        ##### 수정 26.12.12 ###
        dt = None if elapsed_sec is None else float(elapsed_sec)
        self._track_stability(float(target), fog, new_fog, error, dt)
        ##### 수정 26.12.12 끝 ###
        return new_fog, error
    ##### 수정 26.12.11 끝 ###

    def _calculate_step(self, *, target, measured, fog_percent, elapsed_sec=None,
                        laser=None):
        """(새 FOG 듀티, 실제 투과율 오차)를 돌려준다.

        10초 피드백 측정 구간이 끝날 때마다 한 번 호출된다. laser 인자는 기존 호출부 호환용이며,
        두 레이저 채널 모두 같은 단계 조절 알고리즘을 쓴다(어느 레이저인지는 UI의 ON 로직이 정함).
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
        # 10초마다 호출된다. 비정상적으로 긴 시간 간격은 상한을 둬서
        # 화면 멈춤 때문에 관찰 시간이 통째로 지난 것으로 잘못 계산되지 않게 한다.
        dt = min(dt, cfg.interval_sec * 2.0)
        error = measured - target  # 양수 => FOG를 늘려야 함 => 투과율이 낮아짐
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
            # 목표값 수동 변경, 레이저/FOG 선택 변경, 새 자동제어 시작이면
            # 예전 명령을 믿지 않고 관찰을 처음부터 다시 시작한다.
            self._observe_remaining_sec = 0.0
            ##### 수정 26.12.11 ###
            # 앵커 재설정: 현재 듀티를 '초기 듀티'로, 현재 투과율을 기준으로 기록.
            # 투과율이 이미 낮으면(FOG가 작용 중) 응답 확인 상태로 시작한다.
            self._anchor_fog_sum = sum(fog.values())
            self._anchor_baseline = measured
            self._anchor_elapsed = 0.0
            self._settle_remaining_sec = 0.0
            self._response_confirmed = (
                measured < cfg.no_fog_effect_level_percent)
            ##### 수정 26.12.11 끝 ###
        else:
            ##### 수정 26.12.11 ###
            self._anchor_elapsed += dt
            if self._observe_remaining_sec > 0.0:
                self._observe_remaining_sec = max(0.0, self._observe_remaining_sec - dt)
            if self._settle_remaining_sec > 0.0:
                self._settle_remaining_sec = max(0.0, self._settle_remaining_sec - dt)
            ##### 수정 26.12.11 끝 ###
        ##### 수정 26.12.11 ###
        if (not self._response_confirmed and self._anchor_baseline is not None and
                self._anchor_baseline - measured >= cfg.response_drop_percent):
            # FOG 응답 첫 확인: 이후 일정 시간 증가 보류(안개 도달 대기).
            self._response_confirmed = True
            self._settle_remaining_sec = cfg.response_settle_sec
        ##### 수정 26.12.11 끝 ###

        # 변경은 *다음* PWM 주기에 적용된다. 허용 오차(불감대) 안에서는
        # 예측이나 추세와 관계없이 듀티를 바꾸지 않는다.
        step = self._step_size(abs(error))
        ##### 수정 26.12.11 ###
        # --- 증가 요청(error>0)에 대한 시작 보호 ---
        unconfirmed_cap_left = None
        if step > 0.0 and error > 0:
            if not self._response_confirmed:
                allowed_total = cfg.max_unconfirmed_increase_percent * (
                    1 + int(max(0.0, self._anchor_elapsed - cfg.unconfirmed_hold_sec)
                            / max(1e-6, cfg.unconfirmed_hold_sec)))
                if self._anchor_elapsed < cfg.unconfirmed_hold_sec:
                    allowed_total = 0.0
                unconfirmed_cap_left = round(
                    allowed_total - (sum(fog.values()) - self._anchor_fog_sum), 3)
        ##### 수정 26.12.11 끝 ###
        if step == 0.0:
            self._step_state = '목표 범위 유지'
            self._step_reason = f'목표 오차 +/-{cfg.tolerance_percent:g}%p 이내'
        ##### 수정 26.12.11 ###
        elif error > 0 and not self._response_confirmed and unconfirmed_cap_left is not None \
                and unconfirmed_cap_left < 0.05:
            self._step_state = '응답 대기'
            if self._anchor_elapsed < cfg.unconfirmed_hold_sec:
                self._step_reason = (f'FOG 응답 확인 전: 초기 듀티 유지 '
                                     f'({self._anchor_elapsed:.0f}/{cfg.unconfirmed_hold_sec:g}초)')
            else:
                self._step_reason = (f'응답 확인 전 증가 한도 도달 '
                                     f'(+{cfg.max_unconfirmed_increase_percent:g}%p 단위)')
        elif error > 0 and self._settle_remaining_sec > 1e-6:
            self._step_state = '응답 확인 후 대기'
            self._step_reason = (f'첫 응답 확인 후 {cfg.response_settle_sec:g}초 증가 보류 '
                                 f'(잔여 {self._settle_remaining_sec:.0f}초)')
        ##### 수정 26.12.11 끝 ###
        elif self._observe_remaining_sec > 1e-6:
            self._step_state = '반응 관찰 중'
            self._step_reason = f'직전 출력 변경 후 {cfg.observe_after_change_sec:g}초 대기'
        elif (previous_mean is not None and
              error * self._step_rate < 0.0 and
              abs(self._step_rate) >= cfg.moving_toward_target_rate_percent_per_sec):
            # 부호가 반대 => 측정값이 목표 쪽으로 움직이는 중.
            # 움직이는 동안에는 같은 방향 명령을 추가하지 않는다.
            self._step_state = '추세 관찰 중'
            self._step_reason = '이미 목표 방향으로 빠르게 이동 중'
        else:
            ##### 수정 26.12.11 ###
            if error > 0 and unconfirmed_cap_left is not None:
                step = min(step, unconfirmed_cap_left)
            ##### 수정 26.12.11 끝 ###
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
