# -*- coding: utf-8 -*-
"""화면(UI) 디자인 모듈: 색상·글꼴 설정, 공통 위젯, 각 페이지 위젯 배치.

페이지: main(메인), control(난류 제어), pattern(난류 패턴), vapor(수증기), heater_tuning(히터 튜닝).
EquipmentUIDesign 믹스인은 위젯만 만들고, 버튼 동작(click_*, start_* 등)은 메인 컨트롤러가 구현한다.
PLC 통신은 하지 않는다.
"""

# [2026-11-21 재검토 기준본] 최종 Design(7) 반영, 학습 진행 바 제거, 기록정지 클릭 허용
# 아래 행 번호는 본 파일 최종본 기준; 이전 이력은 당시 버전 기준.
# - build_vapor_page: 1015~1070행
# - build_vapor_controls: 1188~1356행
# --------------------------------------------------
# [2026-11-20 2차 수정본] 변경 이력
# 내용: UI 레이아웃 / 그래프 / 버튼·읽기전용 색상
# 행 번호는 이 파일의 최종본 기준 (함수 전체 구간).
# 1차 수정본을 기반으로 하며 기존 PLC 주소/안전 인터록은 변경하지 않음.
# - GradientButton._draw: 278~342행
# - ValueEntry.__init__: 385~418행
# - build_vapor_page: 1010~1063행
# - draw_transmittance_reference: 1085~1120행
# - draw_transmittance_data: 1122~1176행
# - build_vapor_controls: 1178~1347행
# - build_valve_group: 1529~1569행
# 주의: 실제 PLC/광학장치 동작은 현장 검증이 필요함.
# --------------------------------------------------
from __future__ import annotations

import tkinter as tk
import math
from typing import Callable


FAN_LAYOUT = (
    (True, 1),
    (True, 2),
    (False, 1),
    (False, 2),
    (True, 3),
    (True, 4),
    (False, 3),
    (False, 4),
)
FAN_COLUMNS = 4
PATTERN_STAGE_COUNT = 6
PAGE_NAMES = ("main", "control", "pattern", "vapor", "heater_tuning")
DEFAULT_FAN_STATES = (False,) * len(FAN_LAYOUT)
TRANSMITTANCE_CHART_BOUNDS = (65, 18, 1135, 237)


def vapor_elapsed_ticks(start: float, end: float, target_intervals: int = 10) -> list[tuple[float, str]]:
    """현재 확대/스크롤 구간에 맞는 읽기 쉬운 경과시간 눈금 목록 [(초, 표시문자)]을 만든다.

    임의의 스크롤 위치 대신 1/2/5 x 10^n 초 간격을 쓴다. 50초 화면은 5초, 100초는 10초 간격 등.
    스크롤해도 경과시간 축은 기록 시작 기준 절대 시간에 고정된다.
    """
    duration = end - start
    if not all(math.isfinite(v) for v in (start, end)) or duration <= 0:
        return []
    raw_step = duration / max(1, target_intervals)
    magnitude = 10.0 ** math.floor(math.log10(raw_step))
    step = next((factor * magnitude for factor in (1, 2, 5, 10)
                 if factor * magnitude >= raw_step * (1.0 - 1e-12)),
                10 * magnitude)
    # 보이는 시간 범위 전체가 소수가 필요할 때만 소수점을 쓴다.
    decimal_places = max(0, -math.floor(math.log10(step))) if step < 1 else 0
    first_index = math.ceil(start / step - 1e-9)
    last_index = math.floor(end / step + 1e-9)
    ticks = []
    for i in range(first_index, min(last_index + 1, first_index + 20)):
        t = round(i * step, decimal_places + 3)
        if start - 1e-8 <= t <= end + 1e-8:
            ticks.append((t, f"{t:.{decimal_places}f}"))
    return ticks
# 난류 온도 화면 전용: 실제 온도계 번호 1~8 순서.
# PLC 레지스터 읽기와 BIT 판정은 원래의 D3070~D3077 순서를 유지한다.
TURBULENCE_SPACE_DISPLAY_ORDER = (4, 3, 5, 6, 8, 7, 1, 2)


def turbulence_space_display_source(system: int, slot: int) -> tuple[int, int]:
    """난류 Space 온도 화면 칸(system, slot)에 표시할 실제 센서의 (system, slot)을 돌려준다."""
    if system not in (1, 2) or slot not in (1, 2, 3, 4):
        raise ValueError("invalid turbulence Space display position")
    sensor_number = TURBULENCE_SPACE_DISPLAY_ORDER[(system - 1) * 4 + slot - 1]
    return (sensor_number - 1) // 4 + 1, (sensor_number - 1) % 4 + 1


SYSTEM_FIELDS = ("heating", "cooling", "hwind", "cwind", "space")
SYSTEM_INITIAL_SETTINGS = ("0", "0", "0", "0", "0")
SYSTEM_INITIAL_CURRENT = {
    1: ("0", "0", "0", "0", "0"),
    2: ("0", "0", "0", "0", "0"),
}


def numeric_or_text(value: object) -> float | str:
    """숫자로 변환할 수 있으면 float, 아니면 원문 문자열을 반환한다."""
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        return text


def fan_type_name(is_heater: bool) -> str:
    """팬 종류에 맞는 화면 표시명을 반환한다."""
    return "H.Fan" if is_heater else "C.Fan"


def state_text(state: bool) -> str:
    """버튼 상태 표시 문자열을 반환한다."""
    return "ON" if state else "OFF"


def fan_button_text(
    system: int,
    fan_no: int,
    is_heater: bool,
    state: bool,
) -> str:
    """제어·패턴 화면에서 공통으로 사용하는 팬 버튼 문구를 만든다."""
    return (
        f"{system}-{fan_no} {fan_type_name(is_heater)}\n"
        f"{state_text(state)}"
    )


def fan_button_mode(is_heater: bool) -> str:
    """팬 종류에 맞는 버튼 색상 모드를 반환한다."""
    return "red" if is_heater else "cyan"


def valve_button_text(
    valve_no: int,
    direction: str,
    state: bool,
) -> str:
    """밸브 번호와 동작 상태를 버튼 문구로 만든다."""
    return (
        f"밸브 {valve_no} {direction.upper()}\n"
        f"{state_text(state)}"
    )


class UIConfig:
    """창 크기, 색상, 글꼴 등 화면 공통 설정값."""
    WINDOW_W = 1230
    WINDOW_H = 750

    MAIN_BG = "#EAF2F8"
    PANEL_BG = "#F4F8FC"
    GROUP_BG = "#FFFFFF"
    HEADER_BG = "#0B3761"
    BUTTON_BG = "#FAF7EF"
    BUTTON_HOVER = "#E8F2FA"
    ENTRY_BG = "#FFFFFF"
    STATUS_BG = "#424954"
    BORDER = "#A9BED1"
    INPUT_BORDER = "#7E9BB5"
    DIVIDER = "#D5E1EB"
    GRID = "#DCE6EE"
    NAVY = "#0B3761"
    NAVY_DARK = "#082B4C"
    BLUE = "#1456E8"
    GREEN = "#3CCB5A"
    RED = "#EF3340"
    ORANGE = "#FC6A0A"
    CYAN = "#3B7DE0"
    WHITE = "#ffffff"
    BLACK = "#102A43"

    FONT = "Malgun Gothic"
    FONT_DEFAULT = (FONT, 13)
    FONT_BOLD = (FONT, 13, "bold")
    FONT_TITLE = (FONT, 25)


def _rounded_polygon(
    canvas: tk.Canvas,
    x1: int,
    y1: int,
    x2: int,
    y2: int,
    radius: int,
    **kwargs,
) -> int:
    """Canvas에 모서리가 둥근 사각형(다각형)을 그리고 도형 ID를 돌려준다(버튼 배경용)."""
    radius = max(2, min(radius, (x2 - x1) // 2, (y2 - y1) // 2))
    points = [
        x1 + radius, y1, x2 - radius, y1,
        x2, y1, x2, y1 + radius,
        x2, y2 - radius, x2, y2,
        x2 - radius, y2, x1 + radius, y2,
        x1, y2, x1, y2 - radius,
        x1, y1 + radius, x1, y1,
    ]
    return canvas.create_polygon(points, smooth=True, splinesteps=24, **kwargs)


class GradientButton(tk.Canvas):
    """Canvas로 그린 둥근 버튼. toggle=True면 누를 때마다 ON/OFF가 바뀌고 command(state)를 호출한다."""

    def __init__(
        self,
        parent: tk.Misc,
        text: str = "",
        x: int = 0,
        y: int = 0,
        width: int = 80,
        height: int = 32,
        *,
        on: bool = False,
        mode: str = "green",
        command: Callable[[bool], None] | None = None,
        font=UIConfig.FONT_DEFAULT,
        text_color: str = UIConfig.BLACK,
        active_text_color: str | None = None,
        toggle: bool = True,
        radius: int = 10,
        image: tk.PhotoImage | None = None,
        image_y: int | None = None,
        text_y: int | None = None,
        border_color: str | None = None,
        border_width: float | None = None,
        enabled: bool = True,
        disabled_bg: str | None = None,
    ) -> None:
        """버튼을 만들고 parent의 (x, y)에 배치한다. mode는 색상 계열(green/red/cyan/navy/outline 등)."""
        super().__init__(
            parent,
            width=width,
            height=height,
            highlightthickness=0,
            bd=0,
            bg=parent.cget("bg"),
            cursor="hand2",
        )
        self.place(x=x, y=y, width=width, height=height)

        self.button_width = width
        self.button_height = height
        self.mode = mode
        self.state = bool(on)
        self.command = command
        self.font = self._bold_font(font)
        self.text_color = text_color
        self.active_text_color = active_text_color
        self.toggle = toggle
        self.base_text = text
        self.radius = radius
        self.border_color = border_color
        self.border_width = border_width
        self.enabled = bool(enabled)
        self.disabled_bg = disabled_bg
        # 정적인 FOG/FAN 표시에서만 ON 색상의 잠긴 버튼을 쓴다.
        self._show_on_color_when_disabled = False
        self.configure(cursor="hand2" if self.enabled else "arrow")
        self.button_image = image
        self.image_y = image_y
        self.text_y = text_y
        self._hover = False

        self.bind("<Button-1>", self._clicked)
        self.bind("<Enter>", self._entered)
        self.bind("<Leave>", self._left)
        self._draw()

    @staticmethod
    def _bold_font(font):
        """글꼴 튜플을 굵은 글꼴로 바꾼다."""
        if not isinstance(font, tuple) or len(font) < 2:
            return font
        if len(font) == 2:
            return (font[0], font[1], "bold")
        styles = " ".join(str(style) for style in font[2:])
        if "bold" not in styles.lower().split():
            styles = f"{styles} bold".strip()
        return (font[0], font[1], styles)

    def _active_color(self) -> str:
        """mode에 해당하는 강조 색상."""
        return {
            "green": UIConfig.GREEN,
            "red": UIConfig.RED,
            "cyan": UIConfig.CYAN,
            "navy": UIConfig.NAVY,
            "outline": UIConfig.NAVY,
            "danger-outline": UIConfig.RED,
            "card": UIConfig.WHITE,
        }.get(self.mode, UIConfig.GREEN)

    def _draw(self) -> None:
        """현재 상태(ON/비활성/마우스 올림)에 맞춰 버튼을 다시 그린다."""
        self.delete("all")
        width = self.button_width
        height = self.button_height

        # ON 상태는 조작 잠금 여부와 관계없이 녹색을 유지한다.
        if self.state:
            fill = UIConfig.GREEN
        elif not self.enabled:
            fill = UIConfig.BUTTON_BG
        elif self._hover and self.mode != "danger-outline":
            fill = UIConfig.BUTTON_HOVER
        elif self.mode in ("card", "outline", "danger-outline"):
            fill = UIConfig.WHITE
        else:
            fill = UIConfig.BUTTON_BG

        if self.mode == "danger-outline":
            outline = UIConfig.BORDER
        elif self.mode in ("card", "outline", "navy"):
            outline = UIConfig.NAVY
        else:
            outline = UIConfig.BORDER

        _rounded_polygon(
            self,
            1,
            1,
            width - 2,
            height - 2,
            self.radius,
            fill=fill,
            outline=self.border_color if self.border_color is not None else outline,
            width=(self.border_width if self.border_width is not None else
                   1.7 if self.mode in ("card", "outline", "danger-outline") else 1.2),
        )

        if self.state and self.active_text_color is not None:
            draw_text_color = self.active_text_color
        elif self.state and self.mode in (
            "navy", "red", "outline", "danger-outline",
        ):
            draw_text_color = UIConfig.BLACK
        elif self.mode == "danger-outline":
            draw_text_color = UIConfig.RED
        elif self.mode in ("card", "outline"):
            draw_text_color = UIConfig.NAVY
        else:
            draw_text_color = self.text_color

        if self.button_image is not None:
            self.create_image(
                width // 2,
                self.image_y if self.image_y is not None else height // 2,
                image=self.button_image,
            )

        self.create_text(
            width // 2,
            self.text_y if self.text_y is not None else height // 2,
            text=self.base_text,
            fill=draw_text_color,
            font=self.font,
            justify="center",
        )

    def _clicked(self, _event=None) -> None:
        """클릭 처리: 활성 상태면 토글하고 command를 호출한다."""
        if not self.enabled:
            return
        if self.toggle:
            self.state = not self.state
        self._draw()
        if self.command:
            self.command(self.state)

    def _entered(self, _event=None) -> None:
        """마우스가 올라오면 강조 표시."""
        if not self.enabled:
            return
        self._hover = True
        self._draw()

    def _left(self, _event=None) -> None:
        """마우스가 나가면 강조 해제."""
        self._hover = False
        self._draw()

    def set_state(self, state: bool) -> None:
        """ON/OFF 표시 상태를 바꾼다(command는 호출하지 않음)."""
        if self.state == bool(state):
            return
        self.state = bool(state)
        self._draw()

    def set_enabled(self, enabled: bool) -> None:
        """버튼 사용 가능 여부를 바꾼다."""
        self.enabled = bool(enabled)
        self._hover = False
        self.configure(cursor="hand2" if self.enabled else "arrow")
        self._draw()

    def set_text(self, text: str) -> None:
        """버튼 문구를 바꾼다."""
        if self.base_text == text:
            return
        self.base_text = text
        self._draw()


class ValueEntry(tk.Entry):
    """숫자 입력칸(테두리 포함). 숫자로 해석할 수 없는 입력은 막는다."""

    def __init__(
        self,
        parent: tk.Misc,
        x: int,
        y: int,
        width: int,
        height: int,
        value: str = "",
        font=UIConfig.FONT_DEFAULT,
        bg: str = UIConfig.ENTRY_BG,
        fg: str = UIConfig.BLACK,
    ) -> None:
        """입력칸을 만들고 배치한다."""
        self.var = tk.StringVar(value=str(value))
        self.border = tk.Frame(parent, bg=UIConfig.INPUT_BORDER)
        self.border.place(x=x - 1, y=y - 1, width=width + 2, height=height + 2)
        validate_command = (parent.register(self._validate_input), "%P")

        super().__init__(
            parent,
            textvariable=self.var,
            justify="center",
            relief="flat",
            bd=0,
            font=font,
            bg=bg,
            fg=fg,
            insertbackground=fg,
            readonlybackground=UIConfig.STATUS_BG,
            disabledbackground=UIConfig.STATUS_BG,
            validate="key",
            validatecommand=validate_command,
        )
        self.place(x=x, y=y, width=width, height=height)
        self.lift()

    @staticmethod
    def _validate_input(new_value: str) -> bool:
        """입력 중간 상태('', '-', '.')를 포함해 숫자로 해석 가능한지 검사한다."""
        if new_value in ("", "-", ".", "-."):
            return True
        try:
            float(new_value)
            return True
        except ValueError:
            return False

    def get_value(self) -> float | str:
        """입력값(숫자면 float, 아니면 문자열)."""
        return numeric_or_text(self.var.get())

    def set_value(self, value: object) -> None:
        """입력값을 바꾼다(같으면 무시)."""
        text = str(value)
        if self.var.get() != text:
            self.var.set(text)


class StatusBox(tk.Label):
    """읽기 전용 상태 표시 상자(테두리 포함)."""

    def __init__(
        self,
        parent: tk.Misc,
        x: int,
        y: int,
        width: int,
        height: int,
        value: str = "",
        font=UIConfig.FONT_DEFAULT,
        bg: str = UIConfig.STATUS_BG,
        fg: str = UIConfig.BLACK,
    ) -> None:
        """상태 상자를 만들고 배치한다."""
        self.var = tk.StringVar(value=str(value))
        self.border = tk.Frame(parent, bg=UIConfig.INPUT_BORDER)
        self.border.place(x=x - 1, y=y - 1, width=width + 2, height=height + 2)

        super().__init__(
            parent,
            textvariable=self.var,
            anchor="center",
            relief="flat",
            bd=0,
            font=font,
            bg=bg,
            fg=fg,
        )
        self.place(x=x, y=y, width=width, height=height)
        self.lift()

    def set_value(self, value: object) -> None:
        """표시값을 바꾼다(같으면 무시)."""
        text = str(value)
        if self.var.get() != text:
            self.var.set(text)


class TransmittanceStatusBox(StatusBox):
    """투과율 표시 상자. 숫자를 정수 %로 표시하고, 무효값은 '--'."""

    def __init__(self, parent: tk.Misc, x: int, y: int, width: int,
                 height: int, value: str = "0", **kwargs) -> None:
        """투과율 상자를 만든다."""
        super().__init__(parent, x, y, width, height, value, **kwargs)
        self.set_value(value)

    def set_value(self, value: object) -> None:
        """투과율 값을 정수로 반올림해 표시한다."""
        try:
            number = float(value)
            text = f"{number:.0f}" if math.isfinite(number) else "--"
        except (TypeError, ValueError, OverflowError):
            text = str(value)
        super().set_value(text)



class NumericValueLabel(tk.Label):
    """값 뒤에 단위를 붙여 표시하는 라벨."""

    def __init__(
        self,
        parent: tk.Misc,
        x: int,
        y: int,
        width: int,
        height: int,
        value: str,
        unit: str,
        font=UIConfig.FONT_DEFAULT,
        bg: str = UIConfig.GROUP_BG,
        fg: str = UIConfig.BLACK,
    ) -> None:
        """라벨을 만들고 배치한다."""
        self.value = str(value)
        self.unit = unit
        super().__init__(
            parent,
            text=self._display_text(),
            bg=bg,
            fg=fg,
            font=font,
        )
        self.place(x=x, y=y, width=width, height=height)

    def _display_text(self) -> str:
        """값+단위 표시 문자열."""
        return f"{self.value}{self.unit}"

    def get_text_value(self) -> str:
        """단위 없는 값 문자열."""
        return self.value

    def get_value(self) -> float | str:
        """값(숫자면 float)."""
        return numeric_or_text(self.value)

    def set_value(self, value: str) -> None:
        """값을 바꾸고 표시를 갱신한다."""
        self.value = str(value)
        self.configure(text=self._display_text())


class GroupBox(tk.Frame):
    """제목 줄이 있는 그룹 상자 프레임."""

    def __init__(
        self,
        parent: tk.Misc,
        x: int,
        y: int,
        width: int,
        height: int,
        title: str | None = None,
        *,
        title_fg: str = UIConfig.NAVY,
        bg: str = UIConfig.GROUP_BG,
        title_height: int = 31,
        title_font=UIConfig.FONT_BOLD,
    ) -> None:
        """그룹 상자를 만들고 배치한다."""
        super().__init__(
            parent,
            bg=bg,
            highlightbackground=UIConfig.BORDER,
            highlightthickness=1,
        )
        self.place(x=x, y=y, width=width, height=height)

        self.title = tk.Label(
            self,
            text=title or "",
            bg=bg,
            fg=title_fg,
            font=title_font,
        )
        self.title.place(x=2, y=1, width=width - 5, height=title_height)

        self.content = tk.Frame(self, bg=bg, bd=0, highlightthickness=0)
        self.content.place(
            x=2,
            y=title_height + 1,
            width=width - 5,
            height=height - title_height - 4,
        )


class EquipmentUIDesign:
    """장비 UI의 화면 생성과 위젯 배치를 전담하는 디자인 믹스인."""

    def initialize_design(self) -> None:
        """프로그램 창과 모든 화면 위젯을 생성한다."""
        self._configure_window()
        self.selected_pattern_section = "1-1구간"
        self._create_pages()

        self.build_main_page()
        self.build_control_page()
        self.build_pattern_page()
        self.build_vapor_page()
        self.build_heater_tuning_page()
        self.show_page("main")

    def _configure_window(self) -> None:
        """창 제목·크기·배경을 설정한다."""
        self.title("대기환경 모사장비")
        self.geometry(f"{UIConfig.WINDOW_W}x{UIConfig.WINDOW_H}")
        self.resizable(False, False)
        self.configure(bg=UIConfig.MAIN_BG)

    def _create_pages(self) -> None:
        """페이지 프레임들을 만든다."""
        self.page_container = tk.Frame(self, bg=UIConfig.MAIN_BG)
        self.page_container.place(x=0, y=0, width=UIConfig.WINDOW_W, height=UIConfig.WINDOW_H)
        self.pages = {
            name: tk.Frame(self.page_container, bg=UIConfig.MAIN_BG)
            for name in PAGE_NAMES
        }
        for page in self.pages.values():
            page.place(
                x=0, y=0,
                width=UIConfig.WINDOW_W,
                height=UIConfig.WINDOW_H,
            )

    def section_header(
        self,
        parent: tk.Misc,
        x: int,
        y: int,
        width: int,
        height: int,
        text: str,
        font=UIConfig.FONT_TITLE,
    ) -> tk.Label:
        """남색 제목 띠 라벨을 만든다."""
        label = tk.Label(
            parent, text=text, bg=UIConfig.HEADER_BG, fg=UIConfig.WHITE,
            font=font, highlightbackground=UIConfig.BORDER,
            highlightthickness=1,
        )
        label.place(x=x, y=y, width=width, height=height)
        return label

    def add_clock(
        self,
        parent: tk.Misc,
        x: int,
        y: int,
        width: int,
        height: int,
    ) -> None:
        """시계 라벨을 만든다(시각 갱신은 메인 컨트롤러가 함)."""
        label = tk.Label(
            parent, text="", bg=UIConfig.HEADER_BG, fg=UIConfig.WHITE,
            font=(UIConfig.FONT, 22, "bold"), anchor="e", padx=10,
        )
        label.place(x=x, y=y, width=width, height=height)
        self.clock_labels.append(label)

    def build_mode_header(
        self, parent: tk.Misc, page_name: str,
        x: int, y: int, width: int, height: int,
    ) -> None:
        """페이지 상단 머리글(장비 이름, 시계, 화면 전환 버튼)을 만든다."""
        header = tk.Frame(parent, bg=UIConfig.HEADER_BG)
        header.place(x=x, y=y, width=width, height=height)
        tk.Label(
            header, text="대기환경 모사장비 제어 컨트롤러",
            bg=UIConfig.HEADER_BG, fg=UIConfig.WHITE,
            font=(UIConfig.FONT, 22, "bold"),
        ).place(x=0, y=0, width=600, height=height)
        self.add_clock(header, 600, 0, width - 830, height)
        self.clock_labels[-1].configure(font=(UIConfig.FONT, 22, "bold"), padx=2)
        buttons = {}
        for mode, label, button_x in (
            ("manual", "수동", width - 222),
            ("central", "중앙제어", width - 112),
        ):
            buttons[mode] = GradientButton(
                header, label, button_x, (height - 32) // 2, 104, 32,
                on=mode == self.control_mode, mode="green",
                toggle=False, radius=6, font=(UIConfig.FONT, 13),
                text_color=UIConfig.NAVY, border_color=UIConfig.WHITE,
                command=lambda _state, selected=mode: self.set_control_mode(selected),
            )
            buttons[mode].configure(takefocus=1)
            buttons[mode].bind(
                "<Return>", lambda _event, selected=mode: self.set_control_mode(selected)
            )
            buttons[mode].bind(
                "<space>", lambda _event, selected=mode: self.set_control_mode(selected)
            )
        self.control_mode_buttons[page_name] = buttons

    def build_main_page(self) -> None:
        """메인 화면: 메뉴 카드(난류/수증기/히터 튜닝)와 PBIT 상태."""
        page = self.pages["main"]
        outer = tk.Frame(page, bg=UIConfig.MAIN_BG)
        outer.place(x=15, y=10, width=1200, height=705)

        self.build_mode_header(outer, "main", 25, 25, 1150, 60)

        menu_cards = (
            (
                "난류 모듈 제어",
                110,
                "control",
                self.wind_menu_image,
            ),
            (
                "수증기 모듈 제어",
                630,
                "vapor",
                self.water_vapor_menu_image,
            ),
        )
        for text, x, page_name, image in menu_cards:
            GradientButton(
                outer, text, x, 130, 460, 450,
                toggle=False, mode="card", text_color=UIConfig.NAVY,
                font=(UIConfig.FONT, 25, "bold"), radius=12,
                image=image, image_y=170, text_y=365,
                command=lambda _state, name=page_name: self.show_page(name),
            )

        self.build_main_pbit_status(outer)

    def build_main_pbit_status(self, parent: tk.Misc) -> None:
        """메인 화면의 PBIT(전원 투입 자가진단) 결과 표시 영역을 만든다."""
        panel = tk.Frame(
            parent,
            bg=UIConfig.WHITE,
            highlightbackground=UIConfig.NAVY,
            highlightthickness=2,
        )
        panel.place(x=25, y=645, width=1150, height=44)

        self.pbit_status_indicator = tk.Label(
            panel,
            image=self.orange_indicator_image,
            bg=UIConfig.WHITE,
            bd=0,
            highlightthickness=0,
        )
        self.pbit_status_indicator.place(x=42, y=8, width=24, height=24)

        tk.Label(
            panel,
            text="PBIT 점검 결과",
            bg=UIConfig.WHITE,
            fg=UIConfig.NAVY,
            font=(UIConfig.FONT, 14, "bold"),
            anchor="w",
        ).place(x=82, y=2, width=211, height=36)

        tk.Frame(
            panel,
            bg=UIConfig.INPUT_BORDER,
        ).place(x=300, y=7, width=1, height=27)

        self.pbit_status_label = tk.Label(
            panel,
            text="진행중",
            bg=UIConfig.WHITE,
            fg=UIConfig.CYAN,
            font=(UIConfig.FONT, 14, "bold"),
            anchor="w",
        )
        self.pbit_status_label.place(x=338, y=2, width=630, height=36)

        # 기존 HMI와 같은 외곽선/버튼 모양. 결과 내보내기 없음.
        self.pbit_detail_button = GradientButton(
            panel, text="결과 보기", x=995, y=3, width=140, height=34,
            toggle=False, mode="outline", radius=6,
            text_color=UIConfig.NAVY,
            border_color=UIConfig.BORDER, border_width=1.2,
            text_y=15,
            font=(UIConfig.FONT, 12, "bold"),
            command=lambda _state: self.show_pbit_detail(),
        )
        self.pbit_detail_button.configure(takefocus=1)
        self.pbit_detail_button.bind(
            "<Return>", lambda _event: self.show_pbit_detail(),
        )
        self.pbit_detail_button.bind(
            "<space>", lambda _event: self.show_pbit_detail(),
        )

    def set_pbit_result(self, passed: bool | None) -> None:
        """PBIT 결과 표시를 바꾼다(True 정상, False 불량, None 진행중)."""
        color = (UIConfig.CYAN if passed is None
                 else UIConfig.GREEN if passed else UIConfig.ORANGE)
        result_text = "진행중" if passed is None else "정상" if passed else "불량"
        indicator_image = (
            self.green_indicator_image
            if passed
            else self.orange_indicator_image
        )
        self.pbit_status_indicator.configure(image=indicator_image)
        self.pbit_status_label.configure(
            text=result_text,
            fg=color,
        )
        self.refresh_pbit_detail()

    def show_pbit_detail(self) -> None:
        """11개 항목 PBIT 상세 목록 팝업을 기존 HMI 디자인으로 띄운다.

        오른쪽 위 X로만 닫는다. 하단 버튼, 아이콘, CSV 내보내기, 가짜 시험값, 추가 PLC 입출력은 없다.
        """
        popup = getattr(self, "_pbit_detail_window", None)
        if popup is not None:
            try:
                if popup.winfo_exists():
                    popup.lift()
                    popup.focus_force()
                    self.refresh_pbit_detail()
                    return
            except tk.TclError:
                pass

        width, height = 942, 582
        popup = tk.Toplevel(self)
        popup.withdraw()
        popup.overrideredirect(True)
        popup.configure(bg=UIConfig.NAVY)
        popup.transient(self)
        self._pbit_detail_window = popup
        self._pbit_detail_summary = None
        self._pbit_detail_verdict_labels = []

        # HMI 가운데에 두되, 화면에 보이는 좌표 안으로 제한한다.
        self.update_idletasks()
        x = self.winfo_rootx() + (self.winfo_width() - width) // 2
        y = self.winfo_rooty() + (self.winfo_height() - height) // 2
        x = max(0, min(x, self.winfo_screenwidth() - width))
        y = max(0, min(y, self.winfo_screenheight() - height))
        popup.geometry(f"{width}x{height}+{x}+{y}")

        outer = tk.Frame(popup, bg=UIConfig.WHITE,
                         highlightbackground=UIConfig.NAVY,
                         highlightthickness=1)
        outer.place(x=2, y=2, width=width - 4, height=height - 4)
        header = tk.Frame(outer, bg=UIConfig.HEADER_BG, height=51)
        header.place(x=0, y=0, width=width - 4, height=51)
        title = tk.Label(
            header, text="PBIT 점검 결과 상세보기",
            font=(UIConfig.FONT, 17, "bold"),
            bg=UIConfig.HEADER_BG, fg=UIConfig.WHITE,
            anchor="w", padx=26,
        )
        title.place(x=0, y=0, width=width - 75, height=51)
        # X를 Canvas 글자로 그려, 닫기 버튼의 클릭 영역을 옮기거나 줄이지 않고
        # 글자 기준선만 올릴 수 있게 한다.
        close_x = tk.Canvas(
            header, bg=UIConfig.HEADER_BG, bd=0, highlightthickness=0,
            cursor="hand2",
        )
        close_x.place(x=width - 60, y=0, width=50, height=51)
        close_x.create_text(
            25, 20, text="×", font=(UIConfig.FONT, 22, "bold"),
            fill=UIConfig.WHITE, tags="close_symbol",
        )

        def close_popup(_event=None):
            if getattr(self, "_pbit_detail_window", None) is popup:
                self._pbit_detail_window = None
                self._pbit_detail_summary = None
                self._pbit_detail_verdict_labels = []
                self._pbit_detail_row_labels = []
            try:
                popup.destroy()
            except tk.TclError:
                pass

        close_x.bind("<Button-1>", close_popup)
        close_x.bind("<Enter>", lambda _e: close_x.configure(bg="#174A77"))
        close_x.bind("<Leave>", lambda _e: close_x.configure(bg=UIConfig.HEADER_BG))
        popup.bind("<Escape>", close_popup)
        popup.protocol("WM_DELETE_WINDOW", close_popup)

        # 직접 만든 제목줄을 끌어서 창을 옮길 수 있다.
        drag = {"x": 0, "y": 0}
        def drag_start(event):
            drag["x"] = event.x_root - popup.winfo_x()
            drag["y"] = event.y_root - popup.winfo_y()
        def dragging(event):
            popup.geometry(f"+{event.x_root - drag['x']}+{event.y_root - drag['y']}")
        for widget in (header, title):
            widget.bind("<ButtonPress-1>", drag_start)
            widget.bind("<B1-Motion>", dragging)

        body = tk.Frame(outer, bg=UIConfig.WHITE)
        body.place(x=0, y=51, width=width - 4, height=height - 55)
        tk.Label(
            body, text="결과:",
            font=(UIConfig.FONT, 16, "bold"),
            bg=UIConfig.WHITE, fg=UIConfig.BLACK, anchor="w",
        ).place(x=28, y=10, width=68, height=48)
        self._pbit_detail_summary = tk.Label(
            body, text="진행중", font=(UIConfig.FONT, 16, "bold"),
            bg=UIConfig.WHITE, fg=UIConfig.CYAN, anchor="w",
        )
        self._pbit_detail_summary.place(x=103, y=10, width=125, height=48)

        # 격자 구분선이 있는 단순 목록. 판정은 색 글자로만 표시한다.
        table_x, table_y, table_w = 28, 70, 882
        header_h, row_h = 36, 36
        col_widths = (78, 300, 355, 149)
        columns = ("번호", "모듈", "점검 항목", "판정")
        table_h = header_h + row_h * 11 + 2
        table = tk.Frame(body, bg=UIConfig.WHITE,
                         highlightbackground=UIConfig.BORDER,
                         highlightthickness=1)
        table.place(x=table_x, y=table_y, width=table_w, height=table_h)
        hx = 0
        for heading, col_w in zip(columns, col_widths):
            tk.Label(
                table, text=heading, bg="#D9EAFB", fg=UIConfig.NAVY,
                font=(UIConfig.FONT, 12, "bold"),
                anchor="center",
            ).place(x=hx, y=0, width=col_w, height=header_h)
            hx += col_w
        xbounds = (col_widths[0], sum(col_widths[:2]), sum(col_widths[:3]))

        self._pbit_detail_row_labels = []
        for i in range(11):
            yrow = header_h + i * row_h
            if i % 2:
                tk.Frame(table, bg="#F7FAFE").place(
                    x=1, y=yrow, width=table_w - 3, height=row_h - 1)
            # 에어로졸 항목 앞의 구분선
            if i == 5:
                tk.Frame(table, bg=UIConfig.NAVY).place(
                    x=0, y=yrow, width=table_w, height=2)
            elif i > 0:
                tk.Frame(table, bg=UIConfig.DIVIDER).place(
                    x=0, y=yrow, width=table_w, height=1)
            style = {"bg": "#F7FAFE" if i % 2 else UIConfig.WHITE,
                     "fg": UIConfig.BLACK, "font": (UIConfig.FONT, 11, "bold")}
            tk.Label(table, text=str(i + 1), anchor="center", **style).place(
                x=0, y=yrow + 2, width=col_widths[0], height=row_h - 3)
            module_label = tk.Label(table, text="", anchor="w", padx=10, **style)
            module_label.place(
                x=col_widths[0] + 2, y=yrow + 2,
                width=col_widths[1] - 4, height=row_h - 3)
            item_label = tk.Label(table, text="", anchor="w", padx=10, **style)
            item_label.place(
                x=sum(col_widths[:2]) + 2, y=yrow + 2,
                width=col_widths[2] - 4, height=row_h - 3)
            self._pbit_detail_row_labels.append((module_label, item_label))
            verdict = tk.Label(
                table, text="미확인", anchor="center",
                bg="#F7FAFE" if i % 2 else UIConfig.WHITE,
                fg=UIConfig.CYAN, font=(UIConfig.FONT, 12, "bold"),
            )
            verdict.place(x=sum(col_widths[:3]) + 2, y=yrow + 2,
                          width=col_widths[3] - 4, height=row_h - 3)
            self._pbit_detail_verdict_labels.append(verdict)
        # 줄마다 바뀌는 배경 위로 바깥/안쪽 테두리가 보이게 유지한다.
        tk.Frame(table, bg=UIConfig.BORDER).place(x=0, y=0, width=table_w, height=1)
        tk.Frame(table, bg=UIConfig.BORDER).place(x=0, y=header_h - 1,
                                                 width=table_w, height=1)
        tk.Frame(table, bg=UIConfig.BORDER).place(x=0, y=table_h - 1,
                                                 width=table_w, height=1)
        tk.Frame(table, bg=UIConfig.BORDER).place(x=0, y=0, width=1, height=table_h)
        tk.Frame(table, bg=UIConfig.BORDER).place(x=table_w - 1, y=0, width=1, height=table_h)
        for xbound in xbounds:
            tk.Frame(table, bg=UIConfig.DIVIDER).place(
                x=xbound, y=0, width=1, height=table_h)
        # 표의 각 행 뒤에 부모 프레임에 균일한 2px 테두리를 그린다.
        # 표 자식 위젯으로만 그린 테두리는 프레임 강조 영역에 잘릴 수 있고,
        # 특히 Windows에서 아래쪽 테두리가 다른 세 변보다
        # 얇아 보였다.
        border_px = 2
        for edge in (
            (table_x, table_y, table_w, border_px),
            (table_x, table_y + table_h - border_px, table_w, border_px),
            (table_x, table_y, border_px, table_h),
            (table_x + table_w - border_px, table_y, border_px, table_h),
        ):
            tk.Frame(body, bg=UIConfig.BORDER).place(
                x=edge[0], y=edge[1], width=edge[2], height=edge[3])

        popup.deiconify()
        popup.lift()
        popup.focus_force()
        self.refresh_pbit_detail()

    def refresh_pbit_detail(self) -> None:
        """PLC를 다시 읽지 않고 저장된 초기 PBIT 결과로 팝업 표시를 갱신한다."""
        popup = getattr(self, "_pbit_detail_window", None)
        if popup is None:
            return
        try:
            if not popup.winfo_exists():
                return
        except tk.TclError:
            return
        getter = getattr(self, "get_pbit_result_snapshot", None)
        if not callable(getter):
            return
        summary, rows = getter()
        summary_label = getattr(self, "_pbit_detail_summary", None)
        if summary_label is not None:
            summary_color = ("#008A24" if summary == "정상"
                             else UIConfig.ORANGE if summary == "불량"
                             else UIConfig.CYAN)
            summary_label.configure(text=summary, fg=summary_color)
        for (module_label, item_label), verdict_label, (module, item, verdict) in zip(
                getattr(self, "_pbit_detail_row_labels", ()),
                getattr(self, "_pbit_detail_verdict_labels", ()), rows):
            module_label.configure(text=module)
            item_label.configure(text=item)
            verdict_label.configure(
                text=verdict,
                fg="#008A24" if verdict == "정상" else
                   UIConfig.ORANGE if verdict == "불량" else UIConfig.CYAN,
            )

    def build_vapor_page(self) -> None:
        """수증기 화면: 투과율 그래프, 측정값 표시, 제어 패널."""
        page = self.pages["vapor"]
        outer = tk.Frame(page, bg=UIConfig.MAIN_BG)
        outer.place(x=15, y=8, width=1200, height=742)
        self.build_mode_header(outer, "vapor", 18, 12, 1157, 44)

        chart = tk.Canvas(outer, bg=UIConfig.WHITE,
                          highlightbackground=UIConfig.BORDER, highlightthickness=1)
        chart.place(x=18, y=56, width=1157, height=327)
        self.vapor_chart = chart
        self.vapor_chart_scrollbar = tk.Scrollbar(outer, orient="horizontal",
                                                   command=self.scroll_vapor_chart)
        self.draw_transmittance_chart(chart)

        tool = tk.Frame(outer, bg=UIConfig.PANEL_BG, highlightbackground=UIConfig.BORDER,
                        highlightthickness=1)
        tool.place(x=18, y=391, width=1157, height=55)
        tk.Label(tool, text="그래프 표시", bg=UIConfig.PANEL_BG,
                 font=(UIConfig.FONT, 11, "bold")).place(x=7, y=12)
        self.add_vapor_laser_selector(tool, "laser589", "589", 93, 12, 66, 29)
        self.add_vapor_laser_selector(tool, "laser1064", "1064", 165, 12, 78, 29)
        tk.Label(tool, text="X축", bg=UIConfig.PANEL_BG).place(x=259, y=12)
        self.vapor_sample_count_entry = ValueEntry(tool, 286, 10, 60, 30, "1000")
        self.vapor_sample_count_entry.bind("<KeyRelease>",
                                          lambda _e: self.draw_transmittance_data())
        tk.Label(tool, text="개   주기", bg=UIConfig.PANEL_BG).place(x=352, y=12)
        self.vapor_interval_entry = ValueEntry(tool, 410, 10, 52, 30, "1")
        tk.Label(tool, text="sec", bg=UIConfig.PANEL_BG).place(x=465, y=12)
        self.vapor_record_start_button = GradientButton(
            tool, "기록시작", 515, 9, 112, 34, on=False, toggle=False, mode="green",
            command=lambda _s: self.start_vapor_recording())
        self.vapor_record_stop_button = GradientButton(
            tool, "기록정지", 633, 9, 112, 34, on=False, toggle=False, mode="red",
            enabled=True, command=lambda _s: self.stop_vapor_recording())
        self.vapor_clear_button = GradientButton(
            tool, "그래프 초기화", 752, 9, 130, 34, on=False, toggle=False,
            command=lambda _s: self.click_vapor_clear_data())
        self.vapor_clear_button.bind("<ButtonRelease-1>",
                                     lambda _e: self.finish_vapor_clear_feedback())
        self.vapor_usb_button = GradientButton(
            tool, "데이터 저장", 889, 9, 127, 34, on=False, toggle=False,
            # mode="navy", command=lambda _s: self.click_vapor_usb_save())
            command=lambda _s: self.click_vapor_usb_save())

        self.vapor_usb_button.bind("<ButtonRelease-1>",
                                   lambda _e: self.finish_vapor_usb_feedback())
        self.vapor_runtime_label = tk.Label(tool, text="0 m 00 s", bg=UIConfig.NAVY,
                                             fg=UIConfig.WHITE, font=(UIConfig.FONT, 11, "bold"))
        self.vapor_runtime_label.place(x=1023, y=10, width=123, height=32)

        lower = tk.Frame(outer, bg=UIConfig.PANEL_BG)
        lower.place(x=18, y=453, width=1157, height=249)
        self.build_vapor_controls(lower)
        GradientButton(outer, "메인화면", 18, 707, 130, 32, on=True, toggle=False,
                       mode="navy", command=lambda _s: self.show_page("main"))

    def draw_transmittance_chart(self, chart: tk.Canvas) -> None:
        """투과율 그래프의 고정 배경(가로 격자, % 눈금)을 그린다."""
        left, top, right, bottom = TRANSMITTANCE_CHART_BOUNDS

        # 세로 격자선은 실제 경과시간 눈금에 맞춰 다시 그린다.
        # 고정 픽셀 선은 스크롤/확대 후 눈금 글자와 어긋나기 때문이다.

        for value in range(0, 101, 10):
            y = bottom - (value / 100) * (bottom - top)
            chart.create_line(
                left, y, right, y, fill=UIConfig.GRID, width=1,
            )
            label = "100%" if value == 100 else str(value)
            chart.create_text(left - 28, y, text=label,
                              font=(UIConfig.FONT, 10), fill=UIConfig.NAVY)

        chart.create_line(left, top, left, bottom, fill=UIConfig.NAVY, width=2)
        chart.create_line(left, bottom, right, bottom, fill=UIConfig.NAVY, width=2)

        self.draw_transmittance_data()

    def draw_transmittance_reference(self) -> None:
        """선택된 레이저의 목표 투과율 가로선을 그래프에 그린다.

        (비선택 파장은 위의 continue 때문에 실제로는 그리지 않는다. 중앙값 점선 코드는 남아 있음.)
        """
        import statistics
        left, top, right, bottom = TRANSMITTANCE_CHART_BOUNDS
        chart = self.vapor_chart
        chart.delete("vapor_reference")
        selected = getattr(self, "selected_vapor_laser", "laser589")
        colors = {"laser589": "#C5A600", "laser1064": "#D65050"}
        start, end, _ = self.vapor_view_window()
        for laser, caption in (("laser589", "589"), ("laser1064", "1064")):
            if laser not in self.vapor_visible_lasers:
                continue
            if laser != selected:
                continue  # 비선택 파장의 수평선 표시 안 함
            active = laser == selected
            if active:
                try:
                    value = float(self.vapor_transmittance_entries[laser].get_value())
                except (TypeError, ValueError):
                    continue
            else:
                # 비선택 파장은 표시 구간의 실측 투과율 중앙값을 사용한다.
                series = self.vapor_history.points(laser, start, end, limit=2000)
                values = [v for _, v in series if math.isfinite(v)]
                if not values:
                    continue
                value = statistics.median(values)
            if not math.isfinite(value):
                continue
            value = max(0.0, min(100.0, value))
            y = bottom - value / 100.0 * (bottom - top)
            color = colors[laser]
            chart.create_line(left, y, right, y, fill=color, width=1 if active else 1,
                              dash=() if active else (5, 5), tags="vapor_reference")
            chart.create_text(right - (120-100 if active else 15), max(top + 11, y - 13),
                            #   text=f"{caption} : {value:g}%" + ("" if active else " (median)"),
                              text=f"{caption} : {int(value)}%" + ("" if active else " (median)"),
                              anchor="e", fill=color, font=(UIConfig.FONT, 10, "bold"),
                              tags="vapor_reference")

    def draw_transmittance_data(self) -> None:
        """기록된 투과율 데이터를 현재 시간 창에 맞춰 그래프에 그린다."""
        chart = self.vapor_chart
        for tag in ("vapor_data", "vapor_time_axis", "vapor_legend"):
            chart.delete(tag)
        left, top, right, bottom = TRANSMITTANCE_CHART_BOUNDS
        start, end, extent = self.vapor_view_window()
        duration = end - start
        for elapsed, label in vapor_elapsed_ticks(start, end):
            x = left + (elapsed - start) / duration * (right - left)
            chart.create_line(x, top, x, bottom, fill=UIConfig.GRID, width=1,
                              tags="vapor_time_axis")
            chart.create_text(
                x, bottom + 15, text=label,
                anchor="w" if x <= left + 25 else "e" if x >= right - 25 else "center",
                fill=UIConfig.NAVY, font=(UIConfig.FONT, 10), tags="vapor_time_axis",
            )
        chart.create_text((left + right) / 2, bottom + 35, text="경과시간(초)",
                          fill=UIConfig.NAVY, font=(UIConfig.FONT, 11), tags="vapor_time_axis")
        colors = {"laser589": "#C5A600", "laser1064": "#D98D8D"}
        for index, (laser, caption) in enumerate((("laser589", "589 nm"), ("laser1064", "1064 nm"))):
            # 범례는 시간축 제목과 같은 하단 라인 오른쪽에 둔다.
            x = right - 215 + index * 115
            color = colors[laser]
            chart.create_line(x, bottom + 35, x + 25, bottom + 35,
                              fill=color, width=3 if laser == self.selected_vapor_laser else 1,
                              dash=() if laser == self.selected_vapor_laser else (5, 5),
                              tags="vapor_legend")
            chart.create_text(x + 32, bottom + 35, text=caption, anchor="w",
                              fill=color, font=(UIConfig.FONT, 10), tags="vapor_legend")
            if laser not in self.vapor_visible_lasers:
                continue
            series = self.vapor_history.points(laser, start, end, limit=2000)
            points = [coordinate for elapsed, value in series for coordinate in (
                left + (elapsed - start) / duration * (right - left),
                bottom - max(0, min(100, value)) / 100 * (bottom - top),
            )]
            if len(points) == 2:
                x, y = points
                chart.create_oval(x - 2, y - 2, x + 2, y + 2, fill=colors[laser],
                                  outline=colors[laser], tags="vapor_data")
            elif len(points) >= 4:
                chart.create_line(*points, fill=colors[laser],
                                  width=3 if laser == self.selected_vapor_laser else 1,
                                  dash=() if laser == self.selected_vapor_laser else (5, 5),
                                  tags="vapor_data")
        self.vapor_chart_scrollbar.set(start / extent, min(1.0, end / extent))
        if self.vapor_history.times and self.vapor_history.times[-1] > duration:
            self.vapor_chart_scrollbar.place(x=18 + left, y=56 + 294, width=right - left, height=15)
        else:
            self.vapor_chart_scrollbar.place_forget()
        # 중앙값은 기록 추가 및 스크롤마다 새 구간에서 다시 계산한다.
        if hasattr(self, "vapor_transmittance_entries"):
            self.draw_transmittance_reference()
        chart.tag_raise("vapor_reference")

    def build_vapor_controls(self, panel: tk.Misc) -> None:
        """요청 시안과 동일한 의미의 4열 수증기 제어 레이아웃."""
        title_font = (UIConfig.FONT, 13, "bold")
        normal_font = (UIConfig.FONT, 10, "bold")

        def group(x, width, title):
            frame = tk.Frame(panel, bg=UIConfig.GROUP_BG,
                             highlightbackground=UIConfig.BORDER, highlightthickness=1)
            frame.place(x=x, y=0, width=width, height=249)
            tk.Label(frame, text=title, bg=UIConfig.GROUP_BG,
                     font=title_font).place(x=4, y=4, width=width-8, height=28)
            return frame

        action = group(0, 231, "투과율 제어 시작/정지")
        target = group(236, 327, "목표 투과율 설정")
        middle = tk.Frame(panel, bg=UIConfig.PANEL_BG)
        middle.place(x=568, y=0, width=321, height=249)
        right = tk.Frame(panel, bg=UIConfig.PANEL_BG)
        right.place(x=894, y=0, width=263, height=249)

        # INFO/기준값은 삭제하고 선택 파장과 목표만 강조한다.
        self.vapor_control_info_label = tk.Label(
            action, text="# 선택파장 : 589 nm\n\n# 목표투과율 : -- %",
            justify="left", anchor="nw", bg=UIConfig.GROUP_BG,
            font=(UIConfig.FONT, 12, "bold"))
        self.vapor_control_info_label.place(x=13, y=48, width=207, height=77)
        self.vapor_sequence_start_button = GradientButton(
            action, "▶ Start", 10, 139-30, 101, 40, on=False, toggle=False,
            mode="green", command=lambda _s: self.start_vapor_sequence())
        self.vapor_sequence_stop_button = GradientButton(
            action, "■ STOP", 117, 139-30, 104, 40, on=False, toggle=False,
            mode="red", command=lambda _s: self.stop_vapor_sequence())
        self.vapor_dry_button = GradientButton(
            action, "Purge", 10, 185-30, 101, 39, on=False, toggle=False,
            mode="green", command=lambda _s: self.start_vapor_dry_mode())
        self.vapor_dry_minutes_entry = ValueEntry(action, 117, 189-30, 37, 31, "1")
        self.vapor_dry_minutes_entry.configure(state="readonly", fg=UIConfig.WHITE)
        tk.Label(action, text="min", bg=UIConfig.GROUP_BG).place(x=158, y=194-30)
        # Valve 2 전용: 수증기모듈 공급/환수 통합 버튼
        self.vapor_circulation_button = GradientButton(
            action, "냉각수 순환 OFF", 10, 224-25, 211, 40, on=False,
            mode="green", command=lambda state: self.toggle_vapor_circulation(state))

        self.vapor_selected_wavelength_var = tk.StringVar(value=self.selected_vapor_laser)
        tk.Label(target, text="파장", bg=UIConfig.GROUP_BG, font=normal_font).place(x=10, y=39)
        for laser, caption, x in (("laser589", "589", 151), ("laser1064", "1064", 243)):
            tk.Radiobutton(target, text=caption, value=laser,
                           variable=self.vapor_selected_wavelength_var,
                           command=lambda: self.choose_vapor_control_wavelength(
                               self.vapor_selected_wavelength_var.get()),
                           bg=UIConfig.GROUP_BG, font=normal_font, anchor="center",
                           selectcolor=UIConfig.GROUP_BG).place(x=x-7, y=35, width=74, height=30)
        for caption, y in (("기준값(mW)", 74), ("목표투과율(%)", 118),
                           ("현재투과율(%)", 162), ("측정값(mW)", 206)):
            tk.Label(target, text=caption, anchor="w", bg=UIConfig.GROUP_BG,
                     font=(UIConfig.FONT, 10)).place(x=10, y=y, width=126, height=29)
        self.vapor_powermeter_reference_entries = {}
        self.vapor_transmittance_entries = {}
        self.vapor_transmittance_current_boxes = {}
        self.vapor_powermeter_current_boxes = {}
        for laser, x in (("laser589", 138), ("laser1064", 230)):
            self.vapor_powermeter_reference_entries[laser] = ValueEntry(
                target, x, 74, 86, 30, "0", bg=UIConfig.WHITE, fg=UIConfig.BLUE)
            entry = ValueEntry(target, x, 118, 86, 30, "70",
                               bg=UIConfig.WHITE, fg=UIConfig.BLUE)
            entry.bind("<KeyRelease>", self.update_transmittance_reference)
            self.vapor_transmittance_entries[laser] = entry
            # 표시 전용 마스크: 실제 비선택 파장의 목표값은 보존한다.
            mask = tk.Label(target, text="–", bg=UIConfig.STATUS_BG, fg=UIConfig.WHITE,
                            font=(UIConfig.FONT, 13, "bold"))
            mask.place(x=x, y=118, width=86, height=30)
            if not hasattr(self, "vapor_target_masks"):
                self.vapor_target_masks = {}
            self.vapor_target_masks[laser] = mask
            self.vapor_transmittance_current_boxes[laser] = TransmittanceStatusBox(
                target, x, 162, 86, 30, "0", bg=UIConfig.STATUS_BG, fg=UIConfig.WHITE)
            self.vapor_powermeter_current_boxes[laser] = StatusBox(
                target, x, 206, 86, 30, "0", bg=UIConfig.STATUS_BG, fg=UIConfig.WHITE)
        self.vapor_powermeter_entry = self.vapor_powermeter_reference_entries["laser589"]

        optics = tk.Frame(middle, bg=UIConfig.GROUP_BG, highlightbackground=UIConfig.BORDER,
                          highlightthickness=1)
        optics.place(x=0, y=0, width=321, height=105)
        tk.Label(optics, text="레이저·파워미터 제어", bg=UIConfig.GROUP_BG,
                 font=title_font).place(x=4, y=2, width=310, height=27)
        for name, label, x, y in (
            ("laser589", "589 레이저", 10, 33),
            ("powermeter589", "589 파워미터", 164, 33),
            ("laser1064", "1064 레이저", 10, 68),
            ("powermeter1064", "1064 파워미터", 164, 68),
        ):
            self.add_vapor_toggle(optics, name, label, x, y, 145, 30, False)

        heater = tk.Frame(middle, bg=UIConfig.GROUP_BG, highlightbackground=UIConfig.BORDER,
                          highlightthickness=1)
        heater.place(x=0, y=110, width=321, height=139)
        tk.Label(heater, text="투과창 열선 제어", bg=UIConfig.GROUP_BG,
                 font=title_font).place(x=4, y=2, width=311, height=26)
        for text, x in (("SV", 100), ("PV", 162), ("수동제어", 228)):
            tk.Label(heater, text=text, bg=UIConfig.GROUP_BG,
                     font=normal_font).place(x=x, y=29, width=75, height=22)
        self.vapor_heater_entries = {}
        self.vapor_heater_current_boxes = {}
        for no, y in ((1, 53), (2, 80)):
            tk.Label(heater, text=f"열선 {no}(℃)", anchor="w",
                     bg=UIConfig.GROUP_BG).place(x=8, y=y, width=91, height=29)
            self.vapor_heater_entries[no] = ValueEntry(
                heater, 100, y, 59, 23, "60.0", bg=UIConfig.WHITE, fg=UIConfig.BLUE)
            self.vapor_heater_current_boxes[no] = StatusBox(
                heater, 163, y, 59, 23, "0.0", bg=UIConfig.STATUS_BG, fg=UIConfig.WHITE)
            self.add_vapor_toggle(heater, f"heater_wire{no}", "", 227, y, 84, 23,
                                  False, state_separator="")
        tk.Label(heater, text="챔버 내부온도", anchor='w', bg=UIConfig.GROUP_BG,
                 ).place(x=7, y=107, width=123, height=23)
        self.vapor_space_current_box = StatusBox(
            heater, 100, 107, 59, 23, "0.0", bg=UIConfig.STATUS_BG, fg=UIConfig.WHITE)
        # 기존 승온시간 PLC 설정은 삭제하지 않고 비표시 위젯으로 유지한다.
        tk.Label(heater, text="승온시간", anchor='w', bg=UIConfig.GROUP_BG,
                 ).place(x=163, y=107, width=123, height=23)
        self.vapor_rise_time_entry = ValueEntry(heater, 229, 110, 50, 23, "0")
        tk.Label(heater, text="sec", anchor='w', bg=UIConfig.GROUP_BG,
                         ).place(x=285, y=107, width=20, height=23)
        # self.vapor_rise_time_entry.place_forget()

        fan = tk.Frame(right, bg=UIConfig.GROUP_BG, highlightbackground=UIConfig.BORDER,
                       highlightthickness=1)
        fan.place(x=0, y=0, width=263, height=121)
        tk.Label(fan, text="FAN 제어", bg=UIConfig.GROUP_BG,
                 font=title_font).place(x=4, y=3, width=255, height=25)
        tk.Label(fan, text="속도", bg=UIConfig.GROUP_BG).place(x=8, y=39)
        self.vapor_fan_speed_entry = ValueEntry(fan, 51, 35, 68, 30, "50.0")
        tk.Label(fan, text="%", bg=UIConfig.GROUP_BG).place(x=121, y=39)
        self.vapor_fan1_current_box = StatusBox(
            fan, 154, 35, 59, 30, "0", bg=UIConfig.STATUS_BG, fg=UIConfig.WHITE)
        tk.Label(fan, text="rpm", bg=UIConfig.GROUP_BG).place(x=217, y=39)
        for n, x in ((1, 6), (2, 92), (3, 178)):
            self.add_vapor_toggle(fan, f"dehumidifier{n}", f"FAN {n}",
                                  x, 79, 80, 31, False)

        fog = tk.Frame(right, bg=UIConfig.GROUP_BG, highlightbackground=UIConfig.BORDER,
                       highlightthickness=1)
        fog.place(x=0, y=126, width=263, height=123)
        tk.Label(fog, text="FOG 제어상태 확인", bg=UIConfig.GROUP_BG,
                 font=title_font).place(x=4, y=3, width=255, height=25)
        self.vapor_fog_current_boxes = {}
        for n, x in ((1, 6), (2, 92), (3, 178)):
            tk.Label(fog, text=f"FOG {n}", bg=UIConfig.GROUP_BG,
                     font=normal_font).place(x=x, y=33, width=80, height=24)
            self.vapor_fog_current_boxes[n] = ValueEntry(
                fog, x, 59, 80, 30, "10" if n == 2 else "0")
            # 개별 FOG 수동버튼은 기존 PLC/OCE 호환성을 위해 유지하되,
            # 화면에는 자동제어 출력의 현재 설정치만 표시한다.
            hidden = tk.Frame(fog)
            self.add_vapor_toggle(hidden, f"humidifier{n}", f"Fog {n}",
                                  0, 0, 80, 30, False)
        self.vapor_fog_status_label = tk.Label(
            fog, text="FOG OFF", bg=UIConfig.GROUP_BG, anchor="center",
            font=(UIConfig.FONT, 9), fg=UIConfig.NAVY)
        self.vapor_fog_status_label.place(x=5, y=91, width=253, height=18)
        # 종전 589/1064 자동제어 토글은 내부 상태 관리에 계속 사용한다.
        hidden_controls = tk.Frame(panel)
        self.vapor_589_button = GradientButton(
            hidden_controls, "589 제어 OFF", 0, 0, 90, 27, on=False,
            command=lambda enabled: self.toggle_vapor_autocontrol(
                enabled, laser="laser589"))
        self.vapor_1064_button = GradientButton(
            hidden_controls, "1064 제어 OFF", 0, 30, 90, 27, on=False,
            command=lambda enabled: self.toggle_vapor_autocontrol(
                enabled, laser="laser1064"))
        self.vapor_auto_buttons = {
            "laser589": self.vapor_589_button, "laser1064": self.vapor_1064_button}
        self.sync_vapor_laser_display()
        self.update_transmittance_reference()

    def add_vapor_laser_selector(
        self,
        parent: tk.Misc,
        name: str,
        text: str,
        x: int,
        y: int,
        width: int,
        height: int,
    ) -> None:
        """레이저(589/1064) 선택 버튼을 만든다."""
        if self.check_indicator_image.width() > 16:
            self.check_indicator_image = self.check_indicator_image.subsample(2, 2)
            self.uncheck_indicator_image = (
                self.uncheck_indicator_image.subsample(2, 2)
            )
        selected = name in self.vapor_visible_lasers
        label = tk.Label(
            parent,
            text=text,
            image=(
                self.check_indicator_image
                if selected
                else self.uncheck_indicator_image
            ),
            compound="left",
            padx=1,
            bg=UIConfig.GROUP_BG,
            fg=UIConfig.BLACK,
            font=(UIConfig.FONT, 12, "bold"),
            cursor="hand2",
        )
        label.place(x=x, y=y, width=width, height=height)
        label.bind(
            "<Button-1>",
            lambda _event, laser_name=name:
            self.select_vapor_laser(laser_name),
        )
        self.vapor_laser_check_labels[name] = label

    def add_vapor_toggle(
        self, parent: tk.Misc, name: str, label: str,
        x: int, y: int, width: int, height: int, initial_on: bool,
        *, state_separator: str = " ", button_mode: str = "green",
    ) -> None:
        """수증기 장치(FOG/FAN 등) ON/OFF 토글 버튼을 만든다. 누르면 click_vapor_device 호출."""
        button = GradientButton(
            parent, f"{label}{state_separator}{state_text(initial_on)}",
            x, y, width, height, on=initial_on, mode=button_mode,
            font=(UIConfig.FONT, 10), command=None, radius=6,
        )
        button.command = (
            lambda state, n=name, text=label, b=button:
            self.click_vapor_device(n, text, state, b, state_separator=state_separator)
        )
        self.vapor_buttons[name] = button

    def build_control_page(self) -> None:
        """난류 제어 화면: 구간 선택, 밸브, 히터/쿨러 상태, FAN 선택."""
        page = self.pages["control"]
        outer = tk.Frame(page, bg=UIConfig.MAIN_BG)
        outer.place(x=15, y=8, width=1200, height=710)

        self.build_mode_header(outer, "control", 18, 12, 1157, 42)

        zone_panel = tk.Frame(
            outer, bg=UIConfig.PANEL_BG,
            highlightbackground=UIConfig.BORDER, highlightthickness=1,
        )
        zone_panel.place(x=18, y=62, width=320, height=430)
        valve_panel = tk.Frame(
            outer, bg=UIConfig.PANEL_BG,
            highlightbackground=UIConfig.BORDER, highlightthickness=1,
        )
        valve_panel.place(x=18, y=500, width=320, height=148)
        center = tk.Frame(
            outer, bg=UIConfig.PANEL_BG,
            highlightbackground=UIConfig.BORDER, highlightthickness=1,
        )
        center.place(x=346, y=62, width=829, height=586)

        self.build_zone_area(zone_panel)
        self.build_valve_group(valve_panel)
        self.build_system_area(center)

        GradientButton(
            outer, "메인화면", 18, 656, 135, 42, toggle=False,
            on=True, mode="navy", active_text_color=UIConfig.WHITE,
            font=(UIConfig.FONT, 14), command=lambda _s: self.show_page("main"),
        )
        # 히터 PID 화면은 기존 전체 화면 난류 패턴 편집기를 따른다.
        # 화면 이동만으로 PLC 튜닝 명령을 시작하면 안 된다.
        GradientButton(
            outer, "히터 튜닝", 173, 656, 165, 42,
            on=False, mode="green", toggle=False,
            font=(UIConfig.FONT, 13), radius=6,
            command=lambda _s: self.show_page("heater_tuning"),
        )
        cooling_group = tk.Frame(
            outer, bg=UIConfig.GROUP_BG,
            highlightbackground=UIConfig.BORDER, highlightthickness=1,
        )
        self.cooling_mode_button = GradientButton(
            outer, "냉각모드  OFF", 346, 656, 165, 42,
            on=False, mode="green", font=(UIConfig.FONT, 13), radius=6,
            command=self.click_cooling_mode,
        )
        cooling_group.place(x=520, y=656, width=305, height=42)
        self.cooling_setting_labels = []
        for value, unit, x, width in (
            ("0", "℃", 5, 90),
            ("0", "%", 105, 90),
            ("0", " min", 205, 90),
        ):
            label = NumericValueLabel(
                cooling_group,
                x,
                4,
                width,
                34,
                value,
                unit,
                bg=UIConfig.GROUP_BG,
                font=(UIConfig.FONT, 14, "bold"),
            )
            self.cooling_setting_labels.append(label)

        self.save_button = GradientButton(
            outer, "SAVE", 905, 656, 130, 42,
            on=False, mode="outline", toggle=False,
            text_color=UIConfig.NAVY,
            active_text_color=UIConfig.WHITE,
            command=lambda _s: self.save_control(),
        )
        self.recall_button = GradientButton(
            outer, "RECALL", 1045, 656, 130, 42,
            on=False, mode="outline", toggle=False,
            text_color=UIConfig.NAVY,
            active_text_color=UIConfig.WHITE,
            command=lambda _s: self.recall_control(),
        )

    def build_zone_area(self, panel: tk.Misc) -> None:
        """난류강도 설정구간(1-1 ~ 3-10) 선택 버튼 영역을 만든다."""
        box = GroupBox(
            panel,
            10,
            10,
            298,
            357,
            "난류강도 설정구간",
            bg=UIConfig.PANEL_BG,
            title_font=(UIConfig.FONT, 18, "bold"),
        )
        box.configure(highlightthickness=0, bd=0)
        coords = [
            (5, 66), (158, 66), (5, 118), (158, 118), (5, 170),
            (158, 170), (5, 222), (158, 222), (5, 274), (158, 274),
        ]
        for zone, (x, y) in enumerate(coords, start=1):
            button = GradientButton(
                # box.content, f"{self.current_section}-{zone}구간", x, y, 135, 46,
                box.content, f"{ {1: 1064, 2: 589, 3: 532}[self.current_section]}-{zone}", x, y, 135, 46,
                
                on=(zone == 1), mode="green", font=(UIConfig.FONT, 14),
                command=lambda state, z=zone: self.select_pattern_zone(z, state),
            )
            self.zone_buttons.append(button)

        for section in (1, 2, 3):
            button = GradientButton(
                # panel, f"{section}구간",
                panel, f"{ {1: 1064, 2: 589, 3: 532}[section]}nm", # 261130: 이름변경
                17 + (section - 1) * 102, 52, 84, 46,
                on=(section == 1), mode="green", font=(UIConfig.FONT, 14),
                radius=4,
                command=lambda state, s=section: self.select_section(s, state),
            )
            self.section_buttons.append(button)

        GradientButton(
            panel, "난류패턴 설정", 17, 373, 289, 45, toggle=False,
            mode="outline", text_color=UIConfig.NAVY,
            font=(UIConfig.FONT, 14), command=lambda _s: self.open_pattern_page(),
        )

    def build_valve_group(self, panel: tk.Misc) -> None:
        """밸브 OPEN/CLOSE 버튼 그룹을 만든다."""

        tk.Label(
            panel,
            text="밸브 제어",
            bg=UIConfig.PANEL_BG,
            fg=UIConfig.NAVY,
            font=(UIConfig.FONT, 14, "bold"),
        ).place(x=10, y=2, width=300, height=28)

        # 기존 밸브 상태관리용 버튼은 유지하되 화면에서 숨긴다.
        for valve_no in (1, 2):
            for direction in ("in", "out"):
                button = GradientButton(
                    panel,
                    valve_button_text(valve_no, direction, False),
                    0, 0, 140, 50,
                    on=False,
                    mode="green",
                )
                self.valve_buttons[(valve_no, direction)] = button
                button.place_forget()

        # Valve 1 전용: 난류모듈 공급/환수 통합 버튼
        self.turbulence_circulation_button = GradientButton(
            panel,
            "냉각수 순환 OFF",
            15, 34, 290, 50,
            on=False,
            mode="green",
            font=(UIConfig.FONT, 12),
            radius=6,
            command=lambda state:
                self.toggle_turbulence_circulation(state)
        )

    def select_pattern_zone(self, zone: int, state: bool) -> None:
        """패턴 편집 대상 구간을 선택한다."""
        self.click_zone(zone, state)
        if state and self.current_zone == zone:
            self.selected_pattern_section = (
                f"{self.current_section}-{zone}구간"
            )

    def open_pattern_page(self, section: str | None = None) -> None:
        """난류 패턴 설정 화면을 연다."""
        if section is not None:
            self.selected_pattern_section = section
        self.pattern_title.configure(
            text=f"{self.selected_pattern_section} 난류 패턴설정"
        )
        self.show_page("pattern")

    def build_system_area(self, panel: tk.Misc) -> None:
        """난류 모사 히터/쿨러 상태 영역을 만든다."""
        self.system_select_buttons = []

        top = tk.Frame(
            panel, bg=UIConfig.GROUP_BG,
            highlightbackground=UIConfig.BORDER, highlightthickness=1,
        )
        top.place(x=8, y=8, width=806, height=348)

        tk.Label(
            top, text="난류 모사", bg=UIConfig.GROUP_BG,
            font=(UIConfig.FONT, 18, "bold"),
        ).place(x=1, y=1, width=144, height=31)
        label_content = tk.Frame(top, bg=UIConfig.GROUP_BG)
        label_content.place(x=1, y=32, width=144, height=313)
        self.build_system_labels(label_content)

        system_layout = [(145, 328), (475, 328)]
        for system, (x, width) in enumerate(system_layout, start=1):
            tk.Label(
                top, text=f"{system} 히터 · 쿨러", bg=UIConfig.GROUP_BG,
                font=(UIConfig.FONT, 18, "bold"),
            ).place(x=x, y=1, width=width, height=31)
            content = tk.Frame(top, bg=UIConfig.GROUP_BG)
            content.place(x=x, y=32, width=width, height=313)
            select_button = self.build_system_status(content, system)
            self.system_select_buttons.append(select_button)

        tk.Frame(top, bg=UIConfig.DIVIDER).place(x=474, y=3, width=2, height=340)

        self.build_fan_group(panel, 8, 363, 399, 215, 1)
        self.build_fan_group(panel, 415, 363, 399, 215, 2)

    def build_system_labels(self, parent: tk.Misc) -> None:
        """상태 영역 왼쪽의 행 제목(Heating, Cooling, 풍량, Space)을 만든다."""
        bg = UIConfig.GROUP_BG
        labels = (
            "Heating(℃)",
            "Cooling(℃)",
            "H.wind(%)",
            "C.wind(%)",
            "Space(℃)",
        )
        for row, label in enumerate(labels):
            y = 33 + row * 41
            tk.Label(
                parent, text=label, bg=bg,
                font=(UIConfig.FONT, 14, "bold"), anchor="w",
            ).place(x=6, y=y + 1, width=130, height=30)

        tk.Label(
            parent, text="시스템 선택", bg=bg,
            font=(UIConfig.FONT, 14, "bold"), anchor="w",
        ).place(x=6, y=235, width=130, height=34)
        tk.Label(
            parent, text="시스템 가동", bg=bg,
            font=(UIConfig.FONT, 14, "bold"), anchor="w",
        ).place(x=6, y=274, width=130, height=31)

    def build_system_status(
        self,
        parent: tk.Misc,
        system: int,
    ) -> GradientButton:
        """히터 계통 하나의 설정값/현재값/동작 표시 칸을 만든다."""
        bg = UIConfig.GROUP_BG
        # 설정값 앞의 동작 표시등 공간을 확보한다.
        setting_x, setting_width = 30, 140
        current_x, current_width = 175, 140
        action_x, action_width = 10, 305
        paired_box_layout = (
            (setting_x, 67),
            (setting_x + 73, 67),
            (current_x, 67),
            (current_x + 73, 67),
        )

        tk.Label(
            parent, text="설정값", bg=bg,
            font=(UIConfig.FONT, 14, "bold"),
        ).place(
            x=setting_x, y=1, width=setting_width)
        tk.Label(
            parent, text="현재값", bg=bg,
            font=(UIConfig.FONT, 14, "bold"),
        ).place(
            x=current_x, y=1, width=current_width)

        for row, (field, setting, value) in enumerate(
            zip(
                SYSTEM_FIELDS,
                SYSTEM_INITIAL_SETTINGS,
                SYSTEM_INITIAL_CURRENT[system],
            )
        ):
            y = 33 + row * 41
            is_space = field == "space"
            if is_space:
                initial_values = (setting, value, setting, value)
                for sensor_index, (sensor_value, (box_x, box_width)) in enumerate(
                    zip(initial_values, paired_box_layout),
                    start=1,
                ):
                    status = StatusBox(
                        parent,
                        box_x,
                        y,
                        box_width,
                        31,
                        sensor_value,
                        font=(UIConfig.FONT, 14, "bold"),
                        bg=UIConfig.STATUS_BG,
                        fg=UIConfig.WHITE,
                    )
                    self.textboxes[
                        f"system{system}_space{sensor_index}_current"
                    ] = status
                continue

            if system == 2 and field == "cooling":
                continue

            if field in ("hwind", "cwind"):
                for fan_no, (box_x, box_width) in enumerate(
                    paired_box_layout,
                    start=1,
                ):
                    entry = ValueEntry(
                        parent,
                        box_x,
                        y,
                        box_width,
                        31,
                        setting,
                        font=(UIConfig.FONT, 14, "bold"),
                        bg=UIConfig.WHITE,
                        fg=UIConfig.BLUE,
                    )
                    self.textboxes[
                        f"system{system}_{field}{fan_no}_set"
                    ] = entry
                continue

            indicator = tk.Label(
                parent,
                image=self.orange_indicator_image,
                bg=bg,
                bd=0,
                highlightthickness=0,
            )
            indicator.place(x=3, y=y + 4, width=24, height=24)
            self.operation_indicators[(system, field)] = indicator
            entry = ValueEntry(
                parent, setting_x, y, setting_width, 31, setting,
                font=(UIConfig.FONT, 14, "bold"),
                bg=UIConfig.WHITE, fg=UIConfig.BLUE,
            )
            self.textboxes[f"system{system}_{field}_set"] = entry
            if field == "heating":
                # 히터 현재값: 실제 온도 / PID 출력률(%), 각 67px.
                # D3042, D3046 / D3090, D3092는 따로 읽는다.
                # '100.0%'까지 표시되도록 출력률 칸만 12pt로 조절.
                for index, initial in enumerate((value, "0.0%")):
                    box_x, box_width = paired_box_layout[index + 2]
                    status = StatusBox(
                        parent, box_x, y, box_width, 31, initial,
                        font=(UIConfig.FONT, 14 if index == 0 else 12, "bold"),
                        bg=UIConfig.STATUS_BG, fg=UIConfig.WHITE,
                    )
                    if index == 1:
                        # A안: 67px 폭 유지. '100.0%' 표시를 위해 좌우 내부 여백 제거.
                        status.configure(padx=0, pady=0)
                    key = (f"system{system}_heating_current" if index == 0
                           else f"system{system}_heating_output_percent_current")
                    self.textboxes[key] = status
                continue

            status = StatusBox(
                parent, current_x, y, current_width, 31, value,
                font=(UIConfig.FONT, 14, "bold"),
                bg=UIConfig.STATUS_BG, fg=UIConfig.WHITE,
            )
            self.textboxes[f"system{system}_{field}_current"] = status

        select = GradientButton(
            parent, f"OFF", action_x, 235, action_width, 33,
            on=False, mode="green", font=(UIConfig.FONT, 12),
            command=lambda state, s=system: self.on_button(f"system{s}", state),
        )
        if system == 1:
            self.start_button = GradientButton(
                parent, "START", action_x, 274, action_width, 33,
                on=False, toggle=False, mode="green", font=(UIConfig.FONT, 11),
                command=lambda _state: self.on_button("start", True),
            )
        else:
            self.stop_button = GradientButton(
                parent, "STOP", action_x, 274, action_width, 33,
                on=True, toggle=False, mode="red", font=(UIConfig.FONT, 11),
                command=lambda _state: self.on_button("stop", True),
            )
        return select

    def build_fan_group(
        self,
        panel: tk.Misc,
        x: int,
        y: int,
        width: int,
        height: int,
        system: int,
    ) -> None:
        """히터·쿨러 FAN 선택 버튼 그룹을 만든다."""
        group = GroupBox(
            panel, x, y, width, height, f"{system} 히터 · 쿨러 FAN 선택",
            bg=UIConfig.GROUP_BG, title_font=(UIConfig.FONT, 14, "bold"),
        )
        circulation_button = GradientButton(
            group, "기본", 8, 3, 76, 31,
            on=True, toggle=False, mode="green",
            font=(UIConfig.FONT, 10), radius=6,
            command=lambda _state, s=system: self.click_circulation(s),
        )
        self.circulation_buttons[system] = circulation_button
        parent = group.content
        for index, (is_heater, fan_no) in enumerate(FAN_LAYOUT):
            col = index % FAN_COLUMNS
            row = index // FAN_COLUMNS
            item_x = 6 + col * 96
            item_y = 4 + row * 88
            button = GradientButton(
                parent,
                fan_button_text(system, fan_no, is_heater, False),
                item_x, item_y, 90, 49,
                on=False, mode=fan_button_mode(is_heater),
                active_text_color=(None if is_heater else UIConfig.WHITE),
                font=(UIConfig.FONT, 11),
                command=None,
            )
            button_name = f"{'hfan' if is_heater else 'cfan'}{system}_{fan_no}"
            button.command = (
                lambda state, b=button, name=button_name:
                self.on_button(name, state, b)
            )
            self.fan_buttons[(system, is_heater, fan_no)] = button

            rpm_label = tk.Label(
                parent,
                text="0",
                bg=UIConfig.STATUS_BG,
                fg=UIConfig.WHITE,
                font=(UIConfig.FONT, 14, "bold"),
                anchor="e",
                padx=5,
                bd=0,
                highlightthickness=0,
            )
            rpm_label.place(
                x=item_x,
                y=item_y + 52,
                width=90,
                height=28,
            )
            self.fan_rpm_labels[(system, is_heater, fan_no)] = rpm_label

    def show_notice_popup(
        self,
        text: str,
        color: str,
        *,
        duration_ms: int = 1500,
    ) -> None:
        """안내 팝업을 띄운다."""
        if self._notice_popup is not None and self._notice_popup.winfo_exists():
            self._notice_popup.destroy()

        popup = tk.Toplevel(self)
        popup.withdraw()
        self._notice_popup = popup
        popup.overrideredirect(True)
        popup.configure(bg=UIConfig.NAVY_DARK)
        popup.transient(self)

        width, height = 680, 150
        self.update_idletasks()
        tk.Label(
            popup, text=text, bg=UIConfig.NAVY_DARK, fg=color,
            font=(UIConfig.FONT, 28, "bold"),
        ).pack(fill="both", expand=True)
        root_width = max(self.winfo_width(), UIConfig.WINDOW_W)
        root_height = max(self.winfo_height(), UIConfig.WINDOW_H)
        x = self.winfo_rootx() + (root_width - width) // 2
        y = self.winfo_rooty() + (root_height - height) // 2
        popup.geometry(f"{width}x{height}+{x}+{y}")
        popup.deiconify()
        popup.lift()
        popup.attributes("-topmost", True)
        popup.after(duration_ms, lambda p=popup: self.close_notice_popup(p))

    def close_notice_popup(self, popup: tk.Toplevel) -> None:
        """안내 팝업을 닫는다."""
        try:
            if popup.winfo_exists():
                popup.destroy()
        except tk.TclError:
            pass
        if self._notice_popup is popup:
            self._notice_popup = None

    def build_pattern_page(self) -> None:
        """난류 패턴 설정 화면: 히터별 6단계 FAN 패턴과 유지시간."""
        page = self.pages["pattern"]
        outer = tk.Frame(page, bg=UIConfig.MAIN_BG)
        outer.place(x=15, y=8, width=1200, height=734)

        GradientButton(
            outer, "이전화면", 18, 12, 138, 42, toggle=False,
            on=True, mode="navy", active_text_color=UIConfig.WHITE,
            font=(UIConfig.FONT, 14), radius=4,
            command=lambda _s: self.show_page("control"),
        )
        self.pattern_title = self.section_header(
            outer, 164, 12, 1011, 42,
            "1-1구간 난류 패턴설정", (UIConfig.FONT, 22, "bold"),
        )
        self.add_clock(outer, 840, 13, 325, 40)

        self.pattern_buttons = [[], []]
        self.pattern_times = [[], []]
        group_layout = [(18, 572), (604, 571)]
        for system, (x, box_width) in enumerate(group_layout):
            system_box = GroupBox(
                outer, x, 62, box_width, 666,
                f"{system + 1} 히터 · 쿨러 난류패턴설정",
                bg=UIConfig.GROUP_BG,
                title_font=(UIConfig.FONT, 16, "bold"),
                title_height=34,
            )
            system_box.title.place_configure(width=box_width - 4)
            system_box.content.place_configure(
                width=box_width - 4,
                height=666 - 34 - 4,
            )
            for stage in range(PATTERN_STAGE_COUNT):
                buttons, duration = self.build_pattern_stage(
                    system_box.content, system + 1, stage,
                    y=3 + stage * 104,
                    frame_width=box_width - 12,
                )
                self.pattern_buttons[system].append(buttons)
                self.pattern_times[system].append(duration)

    def build_pattern_stage(
        self,
        parent: tk.Misc,
        system: int,
        stage: int,
        y: int,
        frame_width: int,
    ) -> tuple[list[GradientButton], ValueEntry]:
        """패턴 단계 1개(FAN 버튼 8개 + 유지시간 입력)를 만든다."""
        frame = tk.Frame(
            parent, bg=UIConfig.GROUP_BG,
            highlightbackground=UIConfig.BORDER, highlightthickness=1,
        )
        frame.place(x=4, y=y, width=frame_width, height=99)
        tk.Label(
            frame, text=f"{stage + 1}", bg=UIConfig.NAVY,
            fg=UIConfig.WHITE,
            font=(UIConfig.FONT, 11, "bold"),
        ).place(x=3, y=4, width=26, height=90)

        defaults = DEFAULT_FAN_STATES
        buttons = []
        for index, (is_heater, fan_no) in enumerate(FAN_LAYOUT):
            col = index % FAN_COLUMNS
            row = index // FAN_COLUMNS
            button = GradientButton(
                frame,
                fan_button_text(
                    system,
                    fan_no,
                    is_heater,
                    defaults[index],
                ),
                34 + col * 100, 4 + row * 46, 95, 44,
                on=defaults[index], mode=fan_button_mode(is_heater),
                active_text_color=(None if is_heater else UIConfig.WHITE),
                font=(UIConfig.FONT, 9), radius=3,
                command=None,
            )
            button.command = (
                lambda state, b=button, s=system, n=fan_no, h=is_heater:
                self.click_pattern_fan(b, s, n, h, state)
            )
            buttons.append(button)

        duration_x = frame_width - 107
        duration = ValueEntry(frame, duration_x, 25, 54, 33, "0.0")
        tk.Label(
            frame,
            text="sec\n↓",
            bg=UIConfig.GROUP_BG,
            font=(UIConfig.FONT, 12),
        ).place(x=frame_width - 52, y=23, width=45, height=54)
        return buttons, duration

    def build_heater_tuning_page(self) -> None:
        """1-1 ~ 3-10 난류 구간 배치와 같은 전체 화면 PID 표.

        시작/정지 버튼은 히터 PLC 튜닝 전용 기능(heater_tuning_runtime)을 쓴다.
        """
        page = self.pages["heater_tuning"]
        outer = tk.Frame(page, bg=UIConfig.MAIN_BG)
        outer.place(x=15, y=8, width=1200, height=734)

        # 뒤로 버튼은 제목 상자 *옆*의 별도 42px 높이 버튼이다.
        GradientButton(
            outer, "이전화면", 18, 12, 138, 42,
            on=True, mode="navy", toggle=False,
            active_text_color=UIConfig.WHITE,
            font=(UIConfig.FONT, 14), radius=4,
            command=lambda _s: self.show_page("control"),
        )
        self.section_header(
            outer, 164, 12, 1011, 42,
            "히터 튜닝 설정", (UIConfig.FONT, 22, "bold"),
        )
        self.add_clock(outer, 851, 13, 314, 40)

        # 히터 2대, 각각 30개 구간의 독립 P/I/D 설정.
        self.heater_pid_entries = {}
        for heater, (left, box_width) in enumerate(((18, 572), (604, 571)), 1):
            panel = tk.Frame(
                outer, bg=UIConfig.GROUP_BG,
                highlightbackground=UIConfig.BORDER, highlightthickness=1,
            )
            panel.place(x=left, y=62, width=box_width, height=576)
            tk.Label(
                panel, text=f"{heater} 히터", bg="#D4E8FA",
                fg=UIConfig.BLACK, font=(UIConfig.FONT, 20, "bold"),
            ).place(x=4, y=4, width=box_width - 10, height=44)

            label_x, column_x, column_width = 9, (55, 225, 395), 164
            for section in (1, 2, 3):
                x = column_x[section - 1]
                tk.Label(
                    panel, text=f"{section}구간", bg="#D4E8FA",
                    fg=UIConfig.BLACK, font=(UIConfig.FONT, 17, "bold"),
                ).place(x=x, y=56, width=column_width, height=36)
                for column, field in enumerate(("P", "I", "D")):
                    field_x = x + column * 55
                    tk.Label(
                        panel, text=field, bg=UIConfig.NAVY,
                        fg=UIConfig.WHITE, font=(UIConfig.FONT, 14, "bold"),
                        highlightbackground=UIConfig.DIVIDER,
                        highlightthickness=1,
                    ).place(x=field_x, y=97, width=54, height=32)

            for zone in range(1, 11):
                y = 133 + (zone - 1) * 41
                tk.Label(
                    panel, text=str(zone), bg=UIConfig.NAVY,
                    fg=UIConfig.WHITE, font=(UIConfig.FONT, 13, "bold"),
                ).place(x=label_x, y=y, width=37, height=35)
                for section in (1, 2, 3):
                    key = f"{section}-{zone}"
                    stored = self.heater_pid_settings[str(heater)][key]
                    for col, field in enumerate(("P", "I", "D")):
                        entry = ValueEntry(
                            panel, column_x[section - 1] + col * 55,
                            y, 52, 35, stored[field],
                            font=(UIConfig.FONT, 12, "bold"),
                            bg=UIConfig.WHITE, fg=UIConfig.BLUE,
                        )
                        entry.bind(
                            "<FocusOut>",
                            lambda _event: self.save_heater_pid_settings(),
                            add="+",
                        )
                        entry.bind(
                            "<Return>",
                            lambda _event: self.save_heater_pid_settings(),
                            add="+",
                        )
                        self.heater_pid_entries[(heater, key, field)] = entry

        self.heater_tuning_section_var = tk.StringVar(value="1-1구간")
        # 잘못된 구간 이름을 막기 위해 드롭다운은 읽기 전용이다.
        from tkinter import ttk
        style = ttk.Style(outer)
        style.configure(
            "HeaterTune.TCombobox", font=(UIConfig.FONT, 15, "bold"),
            padding=5,
        )
        picker = ttk.Combobox(
            outer, textvariable=self.heater_tuning_section_var,
            state="readonly", style="HeaterTune.TCombobox",
            values=tuple(f"{s}-{z}구간" for s in (1, 2, 3) for z in range(1, 11)),
            font=(UIConfig.FONT, 15, "bold"), justify="center",
        )
        picker.place(x=38, y=656, width=273, height=47)
        self.heater_tuning_section_picker = picker

        self.heater_tuning_start_button = GradientButton(
            outer, "튜닝 시작", 335, 655, 389, 52,
            mode="green", on=True, toggle=False,
            font=(UIConfig.FONT, 20), active_text_color=UIConfig.WHITE,
            command=lambda _s: self.start_heater_pid_tuning(),
        )
        self.heater_tuning_stop_button = GradientButton(
            outer, "튜닝 중지", 748, 655, 389, 52,
            mode="red", on=True, toggle=False,
            font=(UIConfig.FONT, 20), active_text_color=UIConfig.WHITE,
            command=lambda _s: self.stop_heater_pid_tuning(),
        )
