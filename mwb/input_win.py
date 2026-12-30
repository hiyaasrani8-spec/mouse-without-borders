"""Native Win32 ctypes backend for zero-lag hooks, SendInput, and clipboard."""

from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes
from typing import Dict, List, Optional, Tuple

from .input_base import BaseInputBackend, InputCallbacks, ScreenBounds

# Win32 constants
WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_QUIT = 0x0012

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_MOUSEHWHEEL = 0x020E

WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105

LLMHF_INJECTED = 0x00000001
LLKHF_INJECTED = 0x00000010

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_XDOWN = 0x0080
MOUSEEVENTF_XUP = 0x0100
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

CF_UNICODETEXT = 13
CF_HDROP = 15
GMEM_MOVEABLE = 0x0002
GMEM_ZEROINIT = 0x0040

ULONG_PTR = ctypes.c_size_t


class POINT(ctypes.Structure):
    _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]


class DROPFILES(ctypes.Structure):
    _fields_ = [
        ("pFiles", wintypes.DWORD),
        ("pt", POINT),
        ("fNC", wintypes.BOOL),
        ("fWide", wintypes.BOOL),
    ]


def build_dropfiles_payload(paths: List[str]) -> bytes:
    """Build Win32 CF_HDROP (DROPFILES + UTF-16LE double-null-terminated paths) bytes."""
    header = DROPFILES(pFiles=ctypes.sizeof(DROPFILES), pt=POINT(0, 0), fNC=0, fWide=1)
    body = ("\0".join(paths) + "\0\0").encode("utf-16-le")
    return bytes(header) + body


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", POINT),
        ("mouseData", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


HOOKPROC = ctypes.WINFUNCTYPE(wintypes.LPARAM, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)

# Canonical key <-> Windows Virtual-Key mapping
VK_TO_CANONICAL: Dict[int, str] = {
    0x08: "BackSpace",
    0x09: "Tab",
    0x0D: "Return",
    0x10: "Shift_L",
    0x11: "Control_L",
    0x12: "Alt_L",
    0x13: "Pause",
    0x14: "Caps_Lock",
    0x1B: "Escape",
    0x20: "space",
    0x21: "Page_Up",
    0x22: "Page_Down",
    0x23: "End",
    0x24: "Home",
    0x25: "Left",
    0x26: "Up",
    0x27: "Right",
    0x28: "Down",
    0x2C: "Print",
    0x2D: "Insert",
    0x2E: "Delete",
    0x5B: "Super_L",
    0x5C: "Super_R",
    0x5D: "Menu",
    0x6A: "KP_Multiply",
    0x6B: "KP_Add",
    0x6D: "KP_Subtract",
    0x6E: "KP_Decimal",
    0x6F: "KP_Divide",
    0x90: "Num_Lock",
    0xA0: "Shift_L",
    0xA1: "Shift_R",
    0xA2: "Control_L",
    0xA3: "Control_R",
    0xA4: "Alt_L",
    0xA5: "Alt_R",
    0xBA: "semicolon",
    0xBB: "equal",
    0xBC: "comma",
    0xBD: "minus",
    0xBE: "period",
    0xBF: "slash",
    0xC0: "grave",
    0xDB: "bracketleft",
    0xDC: "backslash",
    0xDD: "bracketright",
    0xDE: "apostrophe",
}

for _digit in range(10):
    VK_TO_CANONICAL[0x30 + _digit] = str(_digit)
    VK_TO_CANONICAL[0x60 + _digit] = f"KP_{_digit}"

for _idx in range(26):
    VK_TO_CANONICAL[0x41 + _idx] = chr(ord("a") + _idx)

for _f in range(1, 13):
    VK_TO_CANONICAL[0x6F + _f] = f"F{_f}"

CANONICAL_TO_VK: Dict[str, int] = {}
for _vk, _name in VK_TO_CANONICAL.items():
    CANONICAL_TO_VK.setdefault(_name, _vk)
# Prefer specific left/right VK codes
CANONICAL_TO_VK.update(
    {
        "Shift_L": 0xA0,
        "Shift_R": 0xA1,
        "Control_L": 0xA2,
        "Control_R": 0xA3,
        "Alt_L": 0xA4,
        "Alt_R": 0xA5,
    }
)

EXTENDED_VKS = {
    0x21,
    0x22,
    0x23,
    0x24,
    0x25,
    0x26,
    0x27,
    0x28,
    0x2D,
    0x2E,
    0x5B,
    0x5C,
    0x5D,
    0x6F,
    0xA3,
    0xA5,
}


def _enable_dpi_awareness() -> None:
    user32 = ctypes.windll.user32
    try:
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass


class WindowsInputBackend(BaseInputBackend):
    platform_name = "Windows"

    def __init__(self) -> None:
        _enable_dpi_awareness()
        self.user32 = ctypes.windll.user32
        self.kernel32 = ctypes.windll.kernel32
        self.shell32 = ctypes.windll.shell32
        self._configure_ctypes()

        self._callbacks: Optional[InputCallbacks] = None
        self._remote_capture = False
        self._park_x = 0
        self._park_y = 0
        self._last_x = 0
        self._last_y = 0
        self._ctrl_down = False
        self._alt_down = False

        self._hook_thread: Optional[threading.Thread] = None
        self._hook_thread_id: int = 0
        self._mouse_hook = None
        self._kb_hook = None
        self._mouse_proc_ref = None
        self._kb_proc_ref = None
        self._started_event = threading.Event()

    def _configure_ctypes(self) -> None:
        u = self.user32
        k = self.kernel32

        k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k.GetModuleHandleW.restype = wintypes.HMODULE
        k.GetCurrentThreadId.argtypes = []
        k.GetCurrentThreadId.restype = wintypes.DWORD

        k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = wintypes.HGLOBAL
        k.GlobalLock.argtypes = [wintypes.HGLOBAL]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        k.GlobalUnlock.restype = wintypes.BOOL
        k.GlobalFree.argtypes = [wintypes.HGLOBAL]
        k.GlobalFree.restype = wintypes.HGLOBAL

        self.shell32.DragQueryFileW.argtypes = [
            wintypes.HANDLE,
            wintypes.UINT,
            wintypes.LPWSTR,
            wintypes.UINT,
        ]
        self.shell32.DragQueryFileW.restype = wintypes.UINT

        u.SetWindowsHookExW.argtypes = [
            ctypes.c_int,
            HOOKPROC,
            wintypes.HINSTANCE,
            wintypes.DWORD,
        ]
        u.SetWindowsHookExW.restype = wintypes.HHOOK
        u.UnhookWindowsHookEx.argtypes = [wintypes.HHOOK]
        u.UnhookWindowsHookEx.restype = wintypes.BOOL
        u.CallNextHookEx.argtypes = [
            wintypes.HHOOK,
            ctypes.c_int,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        u.CallNextHookEx.restype = wintypes.LPARAM

        u.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        u.GetMessageW.restype = wintypes.BOOL
        u.PostThreadMessageW.argtypes = [
            wintypes.DWORD,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
        ]
        u.PostThreadMessageW.restype = wintypes.BOOL

        u.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        u.SendInput.restype = wintypes.UINT
        u.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        u.GetCursorPos.restype = wintypes.BOOL
        u.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
        u.SetCursorPos.restype = wintypes.BOOL

        u.OpenClipboard.argtypes = [wintypes.HWND]
        u.OpenClipboard.restype = wintypes.BOOL
        u.CloseClipboard.argtypes = []
        u.CloseClipboard.restype = wintypes.BOOL
        u.EmptyClipboard.argtypes = []
        u.EmptyClipboard.restype = wintypes.BOOL
        u.GetClipboardData.argtypes = [wintypes.UINT]
        u.GetClipboardData.restype = wintypes.HANDLE
        u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        u.SetClipboardData.restype = wintypes.HANDLE
        u.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        u.IsClipboardFormatAvailable.restype = wintypes.BOOL
        u.GetClipboardSequenceNumber.argtypes = []
        u.GetClipboardSequenceNumber.restype = wintypes.DWORD

    def get_screen_bounds(self) -> ScreenBounds:
        left = self.user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
        top = self.user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
        width = self.user32.GetSystemMetrics(SM_CXVIRTUALSCREEN)
        height = self.user32.GetSystemMetrics(SM_CYVIRTUALSCREEN)
        return ScreenBounds(left=left, top=top, width=max(1, width), height=max(1, height))

    def get_cursor_pos(self) -> Tuple[int, int]:
        pt = POINT()
        self.user32.GetCursorPos(ctypes.byref(pt))
        return pt.x, pt.y

    def set_cursor_pos(self, x: int, y: int) -> None:
        self.user32.SetCursorPos(int(x), int(y))
        self._last_x, self._last_y = int(x), int(y)

    def move_cursor_delta(self, dx: int, dy: int) -> Tuple[int, int]:
        x, y = self.get_cursor_pos()
        bounds = self.get_screen_bounds()
        nx = max(bounds.left, min(bounds.right - 1, x + int(dx)))
        ny = max(bounds.top, min(bounds.bottom - 1, y + int(dy)))
        # Absolute virtual-desktop coordinates (0..65535) avoid double OS pointer acceleration
        abs_x = int(((nx - bounds.left) * 65535) / max(1, bounds.width - 1))
        abs_y = int(((ny - bounds.top) * 65535) / max(1, bounds.height - 1))
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = MOUSEINPUT(
            dx=abs_x,
            dy=abs_y,
            mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | 0x4000,  # MOUSEEVENTF_VIRTUALDESK
            time=0,
            dwExtraInfo=0,
        )
        self.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        return self.get_cursor_pos()

    def inject_mouse_button(self, button: str, is_down: bool) -> None:
        flag_map = {
            ("left", True): (MOUSEEVENTF_LEFTDOWN, 0),
            ("left", False): (MOUSEEVENTF_LEFTUP, 0),
            ("right", True): (MOUSEEVENTF_RIGHTDOWN, 0),
            ("right", False): (MOUSEEVENTF_RIGHTUP, 0),
            ("middle", True): (MOUSEEVENTF_MIDDLEDOWN, 0),
            ("middle", False): (MOUSEEVENTF_MIDDLEUP, 0),
            ("x1", True): (MOUSEEVENTF_XDOWN, 1),
            ("x1", False): (MOUSEEVENTF_XUP, 1),
            ("x2", True): (MOUSEEVENTF_XDOWN, 2),
            ("x2", False): (MOUSEEVENTF_XUP, 2),
        }
        entry = flag_map.get((button, is_down))
        if not entry:
            return
        flags, mouse_data = entry
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.union.mi = MOUSEINPUT(dx=0, dy=0, mouseData=mouse_data, dwFlags=flags, time=0, dwExtraInfo=0)
        self.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def inject_mouse_wheel(self, wheel_x: int, wheel_y: int) -> None:
        inputs = []
        if wheel_y:
            inp = INPUT()
            inp.type = INPUT_MOUSE
            inp.union.mi = MOUSEINPUT(
                dx=0,
                dy=0,
                mouseData=ctypes.c_uint32(int(wheel_y)).value,
                dwFlags=MOUSEEVENTF_WHEEL,
                time=0,
                dwExtraInfo=0,
            )
            inputs.append(inp)
        if wheel_x:
            inp = INPUT()
            inp.type = INPUT_MOUSE
            inp.union.mi = MOUSEINPUT(
                dx=0,
                dy=0,
                mouseData=ctypes.c_uint32(int(wheel_x)).value,
                dwFlags=MOUSEEVENTF_HWHEEL,
                time=0,
                dwExtraInfo=0,
            )
            inputs.append(inp)
        if inputs:
            arr = (INPUT * len(inputs))(*inputs)
            self.user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))

    def inject_key(self, canonical_key: str, is_down: bool, swap_ctrl_cmd: bool = True) -> None:
        key = canonical_key
        if swap_ctrl_cmd:
            if key == "Super_L":
                key = "Control_L"
            elif key == "Super_R":
                key = "Control_R"
        vk = CANONICAL_TO_VK.get(key)
        if vk is None:
            return
        flags = 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        if not is_down:
            flags |= KEYEVENTF_KEYUP
        scan = self.user32.MapVirtualKeyW(vk, 0)
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.union.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
        self.user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))

    def set_remote_capture(self, enabled: bool) -> None:
        if enabled == self._remote_capture:
            return
        self._remote_capture = enabled
        if enabled:
            bounds = self.get_screen_bounds()
            self._park_x = bounds.left + bounds.width // 2
            self._park_y = bounds.top + bounds.height // 2
            self.set_cursor_pos(self._park_x, self._park_y)
        else:
            self._last_x, self._last_y = self.get_cursor_pos()

    def start_capture(self, callbacks: InputCallbacks) -> None:
        self._callbacks = callbacks
        self._last_x, self._last_y = self.get_cursor_pos()
        self._started_event.clear()
        self._hook_thread = threading.Thread(target=self._hook_loop, name="MWB-WinHooks", daemon=True)
        self._hook_thread.start()
        self._started_event.wait(timeout=3.0)

    def stop_capture(self) -> None:
        self._remote_capture = False
        if self._hook_thread_id:
            self.user32.PostThreadMessageW(self._hook_thread_id, WM_QUIT, 0, 0)
        if self._hook_thread and self._hook_thread.is_alive():
            self._hook_thread.join(timeout=2.0)
        self._hook_thread_id = 0

    def _hook_loop(self) -> None:
        self._hook_thread_id = self.kernel32.GetCurrentThreadId()
        hmod = self.kernel32.GetModuleHandleW(None)

        def mouse_proc(nCode: int, wParam: int, lParam: int) -> int:
            if nCode >= 0 and self._callbacks is not None:
                info = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
                if not (info.flags & LLMHF_INJECTED):
                    suppress = self._handle_mouse_hook(wParam, info)
                    if suppress:
                        return 1
            return self.user32.CallNextHookEx(self._mouse_hook, nCode, wParam, lParam)

        def kb_proc(nCode: int, wParam: int, lParam: int) -> int:
            if nCode >= 0 and self._callbacks is not None:
                info = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if not (info.flags & LLKHF_INJECTED):
                    suppress = self._handle_kb_hook(wParam, info)
                    if suppress:
                        return 1
            return self.user32.CallNextHookEx(self._kb_hook, nCode, wParam, lParam)

        self._mouse_proc_ref = HOOKPROC(mouse_proc)
        self._kb_proc_ref = HOOKPROC(kb_proc)

        self._mouse_hook = self.user32.SetWindowsHookExW(WH_MOUSE_LL, self._mouse_proc_ref, hmod, 0)
        self._kb_hook = self.user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._kb_proc_ref, hmod, 0)
        self._started_event.set()

        msg = wintypes.MSG()
        while self.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            self.user32.TranslateMessage(ctypes.byref(msg))
            self.user32.DispatchMessageW(ctypes.byref(msg))

        if self._mouse_hook:
            self.user32.UnhookWindowsHookEx(self._mouse_hook)
            self._mouse_hook = None
        if self._kb_hook:
            self.user32.UnhookWindowsHookEx(self._kb_hook)
            self._kb_hook = None

    def _handle_mouse_hook(self, wParam: int, info: MSLLHOOKSTRUCT) -> bool:
        cb = self._callbacks
        if cb is None:
            return False

        if wParam == WM_MOUSEMOVE:
            x, y = info.pt.x, info.pt.y
            if self._remote_capture:
                dx = x - self._park_x
                dy = y - self._park_y
                if dx != 0 or dy != 0:
                    cb.on_mouse_move(x, y, dx, dy)
                return True
            else:
                dx = x - self._last_x
                dy = y - self._last_y
                self._last_x, self._last_y = x, y
                return cb.on_mouse_move(x, y, dx, dy)

        if not self._remote_capture:
            return False

        btn_map = {
            WM_LBUTTONDOWN: ("left", True),
            WM_LBUTTONUP: ("left", False),
            WM_RBUTTONDOWN: ("right", True),
            WM_RBUTTONUP: ("right", False),
            WM_MBUTTONDOWN: ("middle", True),
            WM_MBUTTONUP: ("middle", False),
        }
        if wParam in btn_map:
            btn, down = btn_map[wParam]
            return cb.on_mouse_button(btn, down)

        if wParam in (WM_XBUTTONDOWN, WM_XBUTTONUP):
            xbtn = (info.mouseData >> 16) & 0xFFFF
            btn = "x1" if xbtn == 1 else "x2"
            return cb.on_mouse_button(btn, wParam == WM_XBUTTONDOWN)

        if wParam == WM_MOUSEWHEEL:
            delta = ctypes.c_short((info.mouseData >> 16) & 0xFFFF).value
            return cb.on_mouse_wheel(0, delta)

        if wParam == WM_MOUSEHWHEEL:
            delta = ctypes.c_short((info.mouseData >> 16) & 0xFFFF).value
            return cb.on_mouse_wheel(delta, 0)

        return False

    def _handle_kb_hook(self, wParam: int, info: KBDLLHOOKSTRUCT) -> bool:
        cb = self._callbacks
        if cb is None:
            return False

        vk = int(info.vkCode)
        is_down = wParam in (WM_KEYDOWN, WM_SYSKEYDOWN)

        if vk in (0x11, 0xA2, 0xA3):
            self._ctrl_down = is_down
        elif vk in (0x12, 0xA4, 0xA5):
            self._alt_down = is_down
        elif vk in (0x24, 0x1B) and is_down and self._ctrl_down and self._alt_down:
            # Emergency hotkey: Ctrl + Alt + Home or Ctrl + Alt + Esc
            self._remote_capture = False
            cb.on_emergency_release()
            return True

        if not self._remote_capture:
            return False

        canonical = VK_TO_CANONICAL.get(vk)
        if not canonical:
            return True  # Still suppress unmapped key while on remote screen
        return cb.on_key_event(canonical, is_down, vk)

    def get_clipboard_sequence(self) -> int:
        return int(self.user32.GetClipboardSequenceNumber())

    def get_clipboard_text(self) -> Optional[str]:
        if not self.user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        for _ in range(3):
            if self.user32.OpenClipboard(None):
                try:
                    handle = self.user32.GetClipboardData(CF_UNICODETEXT)
                    if not handle:
                        return None
                    ptr = self.kernel32.GlobalLock(handle)
                    if not ptr:
                        return None
                    try:
                        return ctypes.wstring_at(ptr)
                    finally:
                        self.kernel32.GlobalUnlock(handle)
                finally:
                    self.user32.CloseClipboard()
            time.sleep(0.01)
        return None

    def set_clipboard_text(self, text: str) -> bool:
        data = text.encode("utf-16-le") + b"\x00\x00"
        for _ in range(3):
            if self.user32.OpenClipboard(None):
                try:
                    self.user32.EmptyClipboard()
                    hmem = self.kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
                    if not hmem:
                        return False
                    ptr = self.kernel32.GlobalLock(hmem)
                    if not ptr:
                        return False
                    ctypes.memmove(ptr, data, len(data))
                    self.kernel32.GlobalUnlock(hmem)
                    if not self.user32.SetClipboardData(CF_UNICODETEXT, hmem):
                        self.kernel32.GlobalFree(hmem)
                        return False
                    return True
                finally:
                    self.user32.CloseClipboard()
            time.sleep(0.01)
        return False

    def get_clipboard_files(self) -> List[str]:
        if not self.user32.IsClipboardFormatAvailable(CF_HDROP):
            return []
        for _ in range(3):
            if self.user32.OpenClipboard(None):
                try:
                    hdrop = self.user32.GetClipboardData(CF_HDROP)
                    if not hdrop:
                        return []
                    count = self.shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                    paths: List[str] = []
                    for i in range(count):
                        length = self.shell32.DragQueryFileW(hdrop, i, None, 0)
                        if length <= 0:
                            continue
                        buf = ctypes.create_unicode_buffer(length + 1)
                        self.shell32.DragQueryFileW(hdrop, i, buf, length + 1)
                        if buf.value:
                            paths.append(buf.value)
                    return paths
                finally:
                    self.user32.CloseClipboard()
            time.sleep(0.01)
        return []

    def set_clipboard_files(self, paths: List[str]) -> bool:
        clean = [p for p in paths if p]
        if not clean:
            return False
        payload = build_dropfiles_payload(clean)
        for _ in range(3):
            if self.user32.OpenClipboard(None):
                try:
                    self.user32.EmptyClipboard()
                    hmem = self.kernel32.GlobalAlloc(GMEM_MOVEABLE | GMEM_ZEROINIT, len(payload))
                    if not hmem:
                        return False
                    ptr = self.kernel32.GlobalLock(hmem)
                    if not ptr:
                        self.kernel32.GlobalFree(hmem)
                        return False
                    ctypes.memmove(ptr, payload, len(payload))
                    self.kernel32.GlobalUnlock(hmem)
                    if not self.user32.SetClipboardData(CF_HDROP, hmem):
                        self.kernel32.GlobalFree(hmem)
                        return False
                    return True
                finally:
                    self.user32.CloseClipboard()
            time.sleep(0.01)
        return False
