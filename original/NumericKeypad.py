from __future__ import annotations
import tkinter as tk
from typing import Callable
from Design import GradientButton, UIConfig

class NumericKeypad(tk.Toplevel):
    WIDTH = 360
    HEIGHT = 370
    MAX_LENGTH = 12

    KEY_X = (10, 95, 180, 265)
    KEY_Y = (91, 159, 227, 295)
    KEY_W = 80
    KEY_H = 60

    def __init__(
        self,
        owner: tk.Misc,
        initial_value: str,
        on_submit: Callable[[str], None],
    ) -> None:
        super().__init__(owner)
        self.owner = owner
        self.on_submit = on_submit
        self.buffer = str(initial_value).strip() or "0"
        self.replace_on_next_input = True
        self._closed = False

        self.withdraw()
        self.overrideredirect(True)
        self.configure(bg=UIConfig.NAVY)
        self.transient(owner)

        self.panel = tk.Frame(
            self,
            bg=UIConfig.PANEL_BG,
            highlightbackground=UIConfig.NAVY,
            highlightthickness=2,
        )
        self.panel.place(x=0, y=0, width=self.WIDTH, height=self.HEIGHT)

        self._create_display()
        self._create_keys()

        self.bind("<Key>", self.handle_keyboard)
        self.protocol("WM_DELETE_WINDOW", self.close)

        self.update_idletasks()
        self.center_on_owner()
        self.deiconify()
        self.lift()
        self.attributes("-topmost", True)
        self.grab_set()
        self.after_idle(self.focus_force)

    def _create_display(self) -> None:
        display_band = tk.Frame(self.panel, bg=UIConfig.NAVY)
        display_band.place(x=0, y=0, width=self.WIDTH - 4, height=80)

        self.display_var = tk.StringVar(value=self.buffer)
        tk.Label(
            display_band,
            textvariable=self.display_var,
            bg=UIConfig.WHITE,
            fg=UIConfig.BLUE,
            font=(UIConfig.FONT, 27, "bold"),
            anchor="e",
            padx=15,
            highlightbackground=UIConfig.BORDER,
            highlightthickness=1,
        ).place(x=12, y=10, width=self.WIDTH - 28, height=60)

    def _create_keys(self) -> None:
        key_rows = (
            ("7", "8", "9"),
            ("4", "5", "6"),
            ("1", "2", "3"),
        )
        for row, keys in enumerate(key_rows):
            for column, digit in enumerate(keys):
                self._add_key(
                    digit,
                    column,
                    row,
                    command=lambda value=digit: self.append_digit(value),
                )

        self._add_key(
            "x",
            3,
            0,
            command=self.close,
            mode="danger-outline",
            text_color=UIConfig.RED,
            font=("Segoe UI Symbol", 24),
        )

        self._add_key(
            "←",
            3,
            1,
            command=self.backspace,
            mode="danger-outline",
            text_color=UIConfig.RED,
            font=("Segoe UI Symbol", 22),
        )

        self._add_key("-", 3, 2, command=self.toggle_sign)
        self._add_key("0", 0, 3, command=lambda: self.append_digit("0"))
        self._add_key(".", 1, 3, command=self.append_decimal)

        GradientButton(
            self.panel,
            "↵",
            self.KEY_X[2],
            self.KEY_Y[3],
            self.KEY_W * 2 + 5,
            self.KEY_H,
            on=True,
            toggle=False,
            mode="green",
            active_text_color=UIConfig.WHITE,
            font=("Segoe UI Symbol", 24),
            radius=7,
            command=lambda _state: self.submit(),
        )

    def _add_key(
        self,
        text: str,
        column: int,
        row: int,
        *,
        command: Callable[[], None],
        mode: str = "green",
        text_color: str = UIConfig.NAVY,
        font: tuple = (UIConfig.FONT, 22),
    ) -> None:
        GradientButton(
            self.panel,
            text,
            self.KEY_X[column],
            self.KEY_Y[row],
            self.KEY_W,
            self.KEY_H,
            toggle=False,
            mode=mode,
            text_color=text_color,
            font=font,
            radius=7,
            command=lambda _state: command(),
        )

    def center_on_owner(self) -> None:
        self.owner.update_idletasks()
        owner_width = max(self.owner.winfo_width(), UIConfig.WINDOW_W)
        owner_height = max(self.owner.winfo_height(), UIConfig.WINDOW_H)
        x = self.owner.winfo_rootx() + (owner_width - self.WIDTH) // 2
        y = self.owner.winfo_rooty() + (owner_height - self.HEIGHT) // 2
        self.geometry(f"{self.WIDTH}x{self.HEIGHT}+{x}+{y}")

    def append_digit(self, digit: str) -> None:
        if self.replace_on_next_input:
            self.buffer = digit
            self.replace_on_next_input = False
        elif self.buffer == "0":
            self.buffer = digit
        elif self.buffer == "-0":
            self.buffer = f"-{digit}"
        elif len(self.buffer) < self.MAX_LENGTH:
            self.buffer += digit
        self._refresh_display()

    def append_decimal(self) -> None:
        if self.replace_on_next_input:
            self.buffer = "0."
            self.replace_on_next_input = False
        elif "." not in self.buffer and len(self.buffer) < self.MAX_LENGTH:
            if self.buffer in ("", "-"):
                self.buffer += "0."
            else:
                self.buffer += "."
        self._refresh_display()

    def toggle_sign(self) -> None:
        if self.replace_on_next_input:
            self.buffer = "-"
            self.replace_on_next_input = False
        elif self.buffer.startswith("-"):
            self.buffer = self.buffer[1:] or "0"
        elif len(self.buffer) < self.MAX_LENGTH:
            self.buffer = f"-{self.buffer}"
        self._refresh_display()

    def backspace(self) -> None:
        self.replace_on_next_input = False
        self.buffer = self.buffer[:-1]
        if not self.buffer:
            self.buffer = "0"
        self._refresh_display()

    def _refresh_display(self) -> None:
        self.display_var.set(self.buffer)

    def submit(self) -> None:
        value = self.buffer
        if value in ("", "-", ".", "-."):
            value = "0"
        self.on_submit(value)
        self.close()

    def handle_keyboard(self, event: tk.Event) -> str | None:
        if event.char and event.char.isdigit():
            self.append_digit(event.char)
            return "break"
        if event.char == "." or event.keysym == "KP_Decimal":
            self.append_decimal()
            return "break"
        if event.char == "-" or event.keysym == "KP_Subtract":
            self.toggle_sign()
            return "break"
        if event.keysym == "BackSpace":
            self.backspace()
            return "break"
        if event.keysym in ("Return", "KP_Enter"):
            self.submit()
            return "break"
        if event.keysym == "Escape":
            self.close()
            return "break"
        return None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.grab_current() is self:
                self.grab_release()
        except tk.TclError:
            pass
        if getattr(self.owner, "_numeric_keypad", None) is self:
            self.owner._numeric_keypad = None
        self.destroy()


def attach_numeric_keypad(
    widget: tk.Misc,
    get_value: Callable[[], str],
    set_value: Callable[[str], None],
) -> None:
    if getattr(widget, "_numeric_keypad_bound", False):
        return

    def open_keypad(_event=None) -> str:
        owner = widget.winfo_toplevel()
        current = getattr(owner, "_numeric_keypad", None)
        if current is not None and current.winfo_exists():
            current.close()
        owner._numeric_keypad = NumericKeypad(
            owner,
            initial_value=get_value(),
            on_submit=set_value,
        )
        return "break"

    widget.configure(cursor="hand2")
    widget.bind("<Button-1>", open_keypad)
    widget._numeric_keypad_bound = True
