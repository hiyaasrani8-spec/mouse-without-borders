"""Canonical input event structures and cross-platform backend interface."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, List, Optional, Tuple


@dataclass(frozen=True)
class ScreenBounds:
    left: int
    top: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height


@dataclass
class InputCallbacks:
    """Callbacks invoked by the OS hook thread/queue when capturing local input."""

    on_mouse_move: Callable[[int, int, int, int], bool]
    """Args: (x, y, dx, dy). Return True to suppress local cursor move."""

    on_mouse_button: Callable[[str, bool], bool]
    """Args: (button: left|right|middle|x1|x2, is_down). Return True to suppress."""

    on_mouse_wheel: Callable[[int, int], bool]
    """Args: (wheel_x, wheel_y). Return True to suppress."""

    on_key_event: Callable[[str, bool, int], bool]
    """Args: (canonical_key, is_down, native_code). Return True to suppress."""

    on_emergency_release: Callable[[], None]
    """Triggered immediately by emergency hotkey (Ctrl+Alt+Home)."""


class BaseInputBackend:
    """Platform-specific input capture, injection, screen bounds, and clipboard."""

    platform_name: str = "unknown"

    def start_capture(self, callbacks: InputCallbacks) -> None:
        raise NotImplementedError

    def stop_capture(self) -> None:
        raise NotImplementedError

    def set_remote_capture(self, enabled: bool) -> None:
        """Toggle whether local input is parked and forwarded to a remote machine."""
        raise NotImplementedError

    def get_screen_bounds(self) -> ScreenBounds:
        raise NotImplementedError

    def get_cursor_pos(self) -> Tuple[int, int]:
        raise NotImplementedError

    def set_cursor_pos(self, x: int, y: int) -> None:
        raise NotImplementedError

    def move_cursor_delta(self, dx: int, dy: int) -> Tuple[int, int]:
        raise NotImplementedError

    def inject_mouse_button(self, button: str, is_down: bool) -> None:
        raise NotImplementedError

    def inject_mouse_wheel(self, wheel_x: int, wheel_y: int) -> None:
        raise NotImplementedError

    def inject_key(self, canonical_key: str, is_down: bool, swap_ctrl_cmd: bool = True) -> None:
        raise NotImplementedError

    def get_clipboard_text(self) -> Optional[str]:
        raise NotImplementedError

    def set_clipboard_text(self, text: str) -> bool:
        raise NotImplementedError

    def get_clipboard_files(self) -> List[str]:
        return []

    def set_clipboard_files(self, paths: List[str]) -> bool:
        return False

    def get_clipboard_sequence(self) -> int:
        raise NotImplementedError

    def check_permissions(self) -> Tuple[bool, str]:
        return True, "OK"

    def prompt_permissions(self) -> None:
        return None
