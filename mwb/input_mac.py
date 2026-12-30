"""Native macOS CoreGraphics backend (uses PyObjC if available, else zero-dependency ctypes)."""

from __future__ import annotations

import ctypes
import ctypes.util
import subprocess
import threading
import time
from typing import Dict, List, Optional, Tuple

from .input_base import BaseInputBackend, InputCallbacks, ScreenBounds

try:
    import Quartz
    from AppKit import NSPasteboard, NSPasteboardTypeString
    from ApplicationServices import (
        AXIsProcessTrusted,
        AXIsProcessTrustedWithOptions,
        kAXTrustedCheckOptionPrompt,
    )

    try:
        from AppKit import NSPasteboardURLReadingFileURLsOnlyKey
    except ImportError:
        NSPasteboardURLReadingFileURLsOnlyKey = None
    try:
        from Foundation import NSURL
    except ImportError:
        NSURL = None

    HAS_PYOBJC = True
except ImportError:
    Quartz = None
    NSPasteboard = None
    NSPasteboardTypeString = None
    NSPasteboardURLReadingFileURLsOnlyKey = None
    NSURL = None
    AXIsProcessTrusted = None
    AXIsProcessTrustedWithOptions = None
    kAXTrustedCheckOptionPrompt = None
    HAS_PYOBJC = False

# macOS virtual keycodes (Carbon / HIToolbox Events.h)
MAC_KEYCODE_TO_CANONICAL: Dict[int, str] = {
    0x00: "a",
    0x0B: "b",
    0x08: "c",
    0x02: "d",
    0x0E: "e",
    0x03: "f",
    0x05: "g",
    0x04: "h",
    0x22: "i",
    0x26: "j",
    0x28: "k",
    0x25: "l",
    0x2E: "m",
    0x2D: "n",
    0x1F: "o",
    0x23: "p",
    0x0C: "q",
    0x0F: "r",
    0x01: "s",
    0x11: "t",
    0x20: "u",
    0x09: "v",
    0x0D: "w",
    0x07: "x",
    0x10: "y",
    0x06: "z",
    0x1D: "0",
    0x12: "1",
    0x13: "2",
    0x14: "3",
    0x15: "4",
    0x17: "5",
    0x16: "6",
    0x1A: "7",
    0x1C: "8",
    0x19: "9",
    0x24: "Return",
    0x30: "Tab",
    0x31: "space",
    0x33: "BackSpace",
    0x35: "Escape",
    0x75: "Delete",
    0x73: "Home",
    0x77: "End",
    0x74: "Page_Up",
    0x79: "Page_Down",
    0x7B: "Left",
    0x7C: "Right",
    0x7D: "Down",
    0x7E: "Up",
    0x7A: "F1",
    0x78: "F2",
    0x63: "F3",
    0x76: "F4",
    0x60: "F5",
    0x61: "F6",
    0x62: "F7",
    0x64: "F8",
    0x65: "F9",
    0x6D: "F10",
    0x67: "F11",
    0x6F: "F12",
    0x1B: "minus",
    0x18: "equal",
    0x21: "bracketleft",
    0x1E: "bracketright",
    0x2A: "backslash",
    0x29: "semicolon",
    0x27: "apostrophe",
    0x2B: "comma",
    0x2F: "period",
    0x2C: "slash",
    0x32: "grave",
    0x38: "Shift_L",
    0x3C: "Shift_R",
    0x3B: "Control_L",
    0x3E: "Control_R",
    0x3A: "Alt_L",
    0x3D: "Alt_R",
    0x37: "Super_L",
    0x36: "Super_R",
    0x39: "Caps_Lock",
}

CANONICAL_TO_MAC_KEYCODE: Dict[str, int] = {v: k for k, v in MAC_KEYCODE_TO_CANONICAL.items()}
INJECTED_MARKER = 0x4D5742  # 'MWB'

# CoreGraphics constants
kCGHIDEventTap = 0
kCGSessionEventTap = 1
kCGHeadInsertEventTap = 0
kCGEventTapOptionDefault = 0
kCGEventSourceStateHIDSystemState = 1

kCGEventLeftMouseDown = 1
kCGEventLeftMouseUp = 2
kCGEventRightMouseDown = 3
kCGEventRightMouseUp = 4
kCGEventMouseMoved = 5
kCGEventLeftMouseDragged = 6
kCGEventRightMouseDragged = 7
kCGEventKeyDown = 10
kCGEventKeyUp = 11
kCGEventFlagsChanged = 12
kCGEventScrollWheel = 22
kCGEventOtherMouseDown = 25
kCGEventOtherMouseUp = 26
kCGEventOtherMouseDragged = 27
kCGEventTapDisabledByTimeout = 0xFFFFFFFE
kCGEventTapDisabledByUserInput = 0xFFFFFFFF

kCGMouseButtonLeft = 0
kCGMouseButtonRight = 1
kCGMouseButtonCenter = 2

kCGMouseEventClickState = 1
kCGMouseEventDeltaX = 4
kCGMouseEventDeltaY = 5
kCGScrollWheelEventDeltaAxis1 = 11
kCGScrollWheelEventDeltaAxis2 = 12
kCGScrollWheelEventIsContinuous = 88
kCGEventSourceUserData = 42
kCGKeyboardEventKeycode = 9

kCGEventFlagMaskShift = 0x00020000
kCGEventFlagMaskControl = 0x00040000
kCGEventFlagMaskAlternate = 0x00080000
kCGEventFlagMaskCommand = 0x00100000


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class _CtypesMacBridge:
    """Zero-dependency CoreGraphics + CoreFoundation + pbcopy/pbpaste wrapper."""

    def __init__(self) -> None:
        cg_path = (
            ctypes.util.find_library("CoreGraphics")
            or "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
        )
        cf_path = (
            ctypes.util.find_library("CoreFoundation")
            or "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        as_path = (
            ctypes.util.find_library("ApplicationServices")
            or "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        self.cg = ctypes.CDLL(cg_path)
        self.cf = ctypes.CDLL(cf_path)
        self.app_svc = ctypes.CDLL(as_path)
        self._configure()
        self.event_source = self.cg.CGEventSourceCreate(kCGEventSourceStateHIDSystemState)
        if self.event_source:
            self.cg.CGEventSourceSetLocalEventsSuppressionInterval(self.event_source, 0.0)
        try:
            self.cg.CGSetLocalEventsSuppressionInterval(0.0)
        except Exception:
            pass

    def _configure(self) -> None:
        cg, cf, ap = self.cg, self.cf, self.app_svc

        ap.AXIsProcessTrusted.argtypes = []
        ap.AXIsProcessTrusted.restype = ctypes.c_bool

        cg.CGMainDisplayID.argtypes = []
        cg.CGMainDisplayID.restype = ctypes.c_uint32
        cg.CGDisplayPixelsWide.argtypes = [ctypes.c_uint32]
        cg.CGDisplayPixelsWide.restype = ctypes.c_size_t
        cg.CGDisplayPixelsHigh.argtypes = [ctypes.c_uint32]
        cg.CGDisplayPixelsHigh.restype = ctypes.c_size_t

        cg.CGEventSourceCreate.argtypes = [ctypes.c_int32]
        cg.CGEventSourceCreate.restype = ctypes.c_void_p
        cg.CGEventSourceSetLocalEventsSuppressionInterval.argtypes = [
            ctypes.c_void_p,
            ctypes.c_double,
        ]
        cg.CGEventSourceSetLocalEventsSuppressionInterval.restype = None
        cg.CGSetLocalEventsSuppressionInterval.argtypes = [ctypes.c_double]
        cg.CGSetLocalEventsSuppressionInterval.restype = ctypes.c_int32

        cg.CGEventCreate.argtypes = [ctypes.c_void_p]
        cg.CGEventCreate.restype = ctypes.c_void_p
        cg.CGEventGetLocation.argtypes = [ctypes.c_void_p]
        cg.CGEventGetLocation.restype = _CGPoint
        cg.CGEventSetType.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        cg.CGEventSetType.restype = None

        cg.CGWarpMouseCursorPosition.argtypes = [_CGPoint]
        cg.CGWarpMouseCursorPosition.restype = ctypes.c_int32
        cg.CGAssociateMouseAndMouseCursorPosition.argtypes = [ctypes.c_bool]
        cg.CGAssociateMouseAndMouseCursorPosition.restype = ctypes.c_int32

        cg.CGEventCreateMouseEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            _CGPoint,
            ctypes.c_uint32,
        ]
        cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p

        cg.CGEventCreateKeyboardEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint16,
            ctypes.c_bool,
        ]
        cg.CGEventCreateKeyboardEvent.restype = ctypes.c_void_p

        cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
        cg.CGEventSetFlags.restype = None
        cg.CGEventGetFlags.argtypes = [ctypes.c_void_p]
        cg.CGEventGetFlags.restype = ctypes.c_uint64

        cg.CGEventSetIntegerValueField.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_int64,
        ]
        cg.CGEventSetIntegerValueField.restype = None
        cg.CGEventGetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        cg.CGEventGetIntegerValueField.restype = ctypes.c_int64

        cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        cg.CGEventPost.restype = None

        self.TAP_CALLBACK = ctypes.CFUNCTYPE(
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        cg.CGEventTapCreate.argtypes = [
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint64,
            self.TAP_CALLBACK,
            ctypes.c_void_p,
        ]
        cg.CGEventTapCreate.restype = ctypes.c_void_p
        cg.CGEventTapEnable.argtypes = [ctypes.c_void_p, ctypes.c_bool]
        cg.CGEventTapEnable.restype = None

        cf.CFMachPortCreateRunLoopSource.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_long,
        ]
        cf.CFMachPortCreateRunLoopSource.restype = ctypes.c_void_p
        cf.CFRunLoopGetCurrent.argtypes = []
        cf.CFRunLoopGetCurrent.restype = ctypes.c_void_p
        cf.CFRunLoopAddSource.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
        cf.CFRunLoopAddSource.restype = None
        cf.CFRunLoopRun.argtypes = []
        cf.CFRunLoopRun.restype = None
        cf.CFRunLoopStop.argtypes = [ctypes.c_void_p]
        cf.CFRunLoopStop.restype = None
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None

        self.kCFRunLoopCommonModes = ctypes.c_void_p.in_dll(cf, "kCFRunLoopCommonModes")

    def is_trusted(self) -> bool:
        try:
            return bool(self.app_svc.AXIsProcessTrusted())
        except Exception:
            return True

    def get_main_bounds(self) -> ScreenBounds:
        did = self.cg.CGMainDisplayID()
        w = int(self.cg.CGDisplayPixelsWide(did))
        h = int(self.cg.CGDisplayPixelsHigh(did))
        return ScreenBounds(0, 0, max(1, w), max(1, h))

    def get_cursor_pos(self) -> Tuple[int, int]:
        ev = self.cg.CGEventCreate(None)
        if not ev:
            return 0, 0
        try:
            pt = self.cg.CGEventGetLocation(ev)
            return int(round(pt.x)), int(round(pt.y))
        finally:
            self.cf.CFRelease(ev)

    def warp_cursor(self, x: int, y: int) -> None:
        self.cg.CGWarpMouseCursorPosition(_CGPoint(float(x), float(y)))
        self.cg.CGAssociateMouseAndMouseCursorPosition(True)

    def post_mouse(
        self,
        ev_type: int,
        x: float,
        y: float,
        btn: int,
        dx: int = 0,
        dy: int = 0,
        click_state: int = 0,
    ) -> None:
        ev = self.cg.CGEventCreateMouseEvent(self.event_source, ev_type, _CGPoint(x, y), btn)
        if not ev:
            return
        try:
            if click_state > 0:
                self.cg.CGEventSetIntegerValueField(ev, kCGMouseEventClickState, int(click_state))
            if dx or dy:
                self.cg.CGEventSetIntegerValueField(ev, kCGMouseEventDeltaX, int(dx))
                self.cg.CGEventSetIntegerValueField(ev, kCGMouseEventDeltaY, int(dy))
            self.cg.CGEventSetIntegerValueField(ev, kCGEventSourceUserData, INJECTED_MARKER)
            self.cg.CGEventPost(kCGHIDEventTap, ev)
        finally:
            self.cf.CFRelease(ev)

    def post_scroll(self, lines_x: int, lines_y: int) -> None:
        ev = self.cg.CGEventCreate(self.event_source)
        if not ev:
            return
        try:
            self.cg.CGEventSetType(ev, kCGEventScrollWheel)
            self.cg.CGEventSetIntegerValueField(ev, kCGScrollWheelEventIsContinuous, 0)
            self.cg.CGEventSetIntegerValueField(ev, kCGScrollWheelEventDeltaAxis1, int(lines_y))
            self.cg.CGEventSetIntegerValueField(ev, kCGScrollWheelEventDeltaAxis2, int(lines_x))
            self.cg.CGEventSetIntegerValueField(ev, kCGEventSourceUserData, INJECTED_MARKER)
            self.cg.CGEventPost(kCGHIDEventTap, ev)
        finally:
            self.cf.CFRelease(ev)

    def post_key(
        self, keycode: int, is_down: bool, modifiers: int, is_modifier: bool = False
    ) -> None:
        ev = self.cg.CGEventCreateKeyboardEvent(self.event_source, keycode, bool(is_down))
        if not ev:
            return
        try:
            if is_modifier:
                self.cg.CGEventSetType(ev, kCGEventFlagsChanged)
            self.cg.CGEventSetFlags(ev, modifiers)
            self.cg.CGEventSetIntegerValueField(ev, kCGEventSourceUserData, INJECTED_MARKER)
            self.cg.CGEventPost(kCGHIDEventTap, ev)
        finally:
            self.cf.CFRelease(ev)


class MacInputBackend(BaseInputBackend):
    platform_name = "macOS"

    def __init__(self) -> None:
        self._use_pyobjc = HAS_PYOBJC
        self._bridge = None if HAS_PYOBJC else _CtypesMacBridge()
        self._event_source = None
        if self._use_pyobjc:
            self._event_source = Quartz.CGEventSourceCreate(kCGEventSourceStateHIDSystemState)
            if self._event_source is not None:
                Quartz.CGEventSourceSetLocalEventsSuppressionInterval(self._event_source, 0.0)
            try:
                Quartz.CGSetLocalEventsSuppressionInterval(0.0)
            except Exception:
                pass

        self._callbacks: Optional[InputCallbacks] = None
        self._remote_capture = False
        self._park_x = 0.0
        self._park_y = 0.0
        self._last_x = 0.0
        self._last_y = 0.0

        self._left_down = False
        self._right_down = False
        self._middle_down = False
        self._active_modifiers = 0

        # Track double/triple click state
        self._last_click_time = 0.0
        self._last_click_btn = ""
        self._last_click_pos = (0, 0)
        self._click_count = 1

        self._tap = None
        self._tap_cb_ref = None
        self._run_loop = None
        self._thread: Optional[threading.Thread] = None
        self._started = threading.Event()
        self._clip_cache = ""
        self._clip_files_cache: Tuple[str, ...] = ()
        self._clip_last_osascript = 0.0
        self._clip_seq = 0

    def check_permissions(self) -> Tuple[bool, str]:
        trusted = True
        if self._use_pyobjc and AXIsProcessTrusted is not None:
            trusted = bool(AXIsProcessTrusted())
        elif self._bridge is not None:
            trusted = self._bridge.is_trusted()
        if not trusted:
            return (
                False,
                "Accessibility permission required: System Settings > Privacy & Security > Accessibility (remove & re-add MouseWithoutBorders).",
            )
        return True, "OK"

    def prompt_permissions(self) -> None:
        if self._use_pyobjc and AXIsProcessTrustedWithOptions is not None:
            try:
                AXIsProcessTrustedWithOptions({kAXTrustedCheckOptionPrompt: True})
            except Exception:
                pass
        try:
            subprocess.Popen(
                [
                    "open",
                    "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
                ]
            )
        except Exception:
            pass

    def get_screen_bounds(self) -> ScreenBounds:
        if self._use_pyobjc:
            err, displays, _count = Quartz.CGGetActiveDisplayList(16, None, None)
            if err != 0 or not displays:
                rect = Quartz.CGDisplayBounds(Quartz.CGMainDisplayID())
                return ScreenBounds(
                    int(rect.origin.x),
                    int(rect.origin.y),
                    max(1, int(rect.size.width)),
                    max(1, int(rect.size.height)),
                )
            min_x = min(int(Quartz.CGDisplayBounds(d).origin.x) for d in displays)
            min_y = min(int(Quartz.CGDisplayBounds(d).origin.y) for d in displays)
            max_x = max(
                int(Quartz.CGDisplayBounds(d).origin.x + Quartz.CGDisplayBounds(d).size.width)
                for d in displays
            )
            max_y = max(
                int(Quartz.CGDisplayBounds(d).origin.y + Quartz.CGDisplayBounds(d).size.height)
                for d in displays
            )
            return ScreenBounds(min_x, min_y, max(1, max_x - min_x), max(1, max_y - min_y))
        assert self._bridge is not None
        return self._bridge.get_main_bounds()

    def get_cursor_pos(self) -> Tuple[int, int]:
        if self._use_pyobjc:
            ev = Quartz.CGEventCreate(None)
            pt = Quartz.CGEventGetLocation(ev)
            return int(round(pt.x)), int(round(pt.y))
        assert self._bridge is not None
        return self._bridge.get_cursor_pos()

    def set_cursor_pos(self, x: int, y: int) -> None:
        bounds = self.get_screen_bounds()
        nx = max(bounds.left, min(bounds.right - 1, int(x)))
        ny = max(bounds.top, min(bounds.bottom - 1, int(y)))
        if self._use_pyobjc:
            Quartz.CGWarpMouseCursorPosition((nx, ny))
            Quartz.CGAssociateMouseAndMouseCursorPosition(True)
        else:
            assert self._bridge is not None
            self._bridge.warp_cursor(nx, ny)
        self._last_x, self._last_y = float(nx), float(ny)

    def move_cursor_delta(self, dx: int, dy: int) -> Tuple[int, int]:
        x, y = self.get_cursor_pos()
        bounds = self.get_screen_bounds()
        nx = max(bounds.left, min(bounds.right - 1, x + int(dx)))
        ny = max(bounds.top, min(bounds.bottom - 1, y + int(dy)))

        if self._left_down:
            ev_type, btn = kCGEventLeftMouseDragged, kCGMouseButtonLeft
        elif self._right_down:
            ev_type, btn = kCGEventRightMouseDragged, kCGMouseButtonRight
        elif self._middle_down:
            ev_type, btn = kCGEventOtherMouseDragged, kCGMouseButtonCenter
        else:
            ev_type, btn = kCGEventMouseMoved, kCGMouseButtonLeft

        if self._use_pyobjc:
            Quartz.CGWarpMouseCursorPosition((nx, ny))
            Quartz.CGAssociateMouseAndMouseCursorPosition(True)
            ev = Quartz.CGEventCreateMouseEvent(self._event_source, ev_type, (nx, ny), btn)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventDeltaX, int(dx))
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGMouseEventDeltaY, int(dy))
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, INJECTED_MARKER)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        else:
            assert self._bridge is not None
            self._bridge.warp_cursor(int(nx), int(ny))
            self._bridge.post_mouse(ev_type, float(nx), float(ny), btn, dx, dy)
        return int(nx), int(ny)

    def inject_mouse_button(self, button: str, is_down: bool) -> None:
        x, y = self.get_cursor_pos()
        if button == "left":
            self._left_down = is_down
            ev_type = kCGEventLeftMouseDown if is_down else kCGEventLeftMouseUp
            btn = kCGMouseButtonLeft
        elif button == "right":
            self._right_down = is_down
            ev_type = kCGEventRightMouseDown if is_down else kCGEventRightMouseUp
            btn = kCGMouseButtonRight
        else:
            self._middle_down = is_down
            ev_type = kCGEventOtherMouseDown if is_down else kCGEventOtherMouseUp
            btn = kCGMouseButtonCenter

        if is_down:
            now = time.monotonic()
            dist = abs(x - self._last_click_pos[0]) + abs(y - self._last_click_pos[1])
            if button == self._last_click_btn and (now - self._last_click_time) <= 0.45 and dist <= 8:
                self._click_count = min(3, self._click_count + 1)
            else:
                self._click_count = 1
            self._last_click_time = now
            self._last_click_btn = button
            self._last_click_pos = (x, y)

        if self._use_pyobjc:
            ev = Quartz.CGEventCreateMouseEvent(self._event_source, ev_type, (x, y), btn)
            Quartz.CGEventSetIntegerValueField(ev, kCGMouseEventClickState, self._click_count)
            Quartz.CGEventSetFlags(ev, self._active_modifiers)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, INJECTED_MARKER)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        else:
            assert self._bridge is not None
            self._bridge.post_mouse(
                ev_type, float(x), float(y), btn, click_state=self._click_count
            )

    def inject_mouse_wheel(self, wheel_x: int, wheel_y: int) -> None:
        lines_y = int(round(wheel_y / 30.0)) if wheel_y else 0
        lines_x = int(round(-wheel_x / 30.0)) if wheel_x else 0
        if lines_y == 0 and wheel_y != 0:
            lines_y = 1 if wheel_y > 0 else -1
        if lines_x == 0 and wheel_x != 0:
            lines_x = -1 if wheel_x > 0 else 1

        if self._use_pyobjc:
            ev = Quartz.CGEventCreateScrollWheelEvent(
                self._event_source, Quartz.kCGScrollEventUnitLine, 2, lines_y, lines_x
            )
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, INJECTED_MARKER)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        else:
            assert self._bridge is not None
            self._bridge.post_scroll(lines_x, lines_y)

    def inject_key(self, canonical_key: str, is_down: bool, swap_ctrl_cmd: bool = True) -> None:
        key = canonical_key
        if swap_ctrl_cmd:
            if key == "Control_L":
                key = "Super_L"
            elif key == "Control_R":
                key = "Super_R"
            elif key == "Super_L":
                key = "Control_L"
            elif key == "Super_R":
                key = "Control_R"

        mod_flags = {
            "Shift_L": kCGEventFlagMaskShift,
            "Shift_R": kCGEventFlagMaskShift,
            "Control_L": kCGEventFlagMaskControl,
            "Control_R": kCGEventFlagMaskControl,
            "Alt_L": kCGEventFlagMaskAlternate,
            "Alt_R": kCGEventFlagMaskAlternate,
            "Super_L": kCGEventFlagMaskCommand,
            "Super_R": kCGEventFlagMaskCommand,
        }
        is_modifier = key in mod_flags
        if is_modifier:
            if is_down:
                self._active_modifiers |= mod_flags[key]
            else:
                self._active_modifiers &= ~mod_flags[key]

        keycode = CANONICAL_TO_MAC_KEYCODE.get(key)
        if keycode is None:
            return
        if self._use_pyobjc:
            ev = Quartz.CGEventCreateKeyboardEvent(self._event_source, keycode, is_down)
            if is_modifier:
                Quartz.CGEventSetType(ev, kCGEventFlagsChanged)
            Quartz.CGEventSetFlags(ev, self._active_modifiers)
            Quartz.CGEventSetIntegerValueField(ev, Quartz.kCGEventSourceUserData, INJECTED_MARKER)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        else:
            assert self._bridge is not None
            self._bridge.post_key(keycode, is_down, self._active_modifiers, is_modifier=is_modifier)

    def set_remote_capture(self, enabled: bool) -> None:
        if enabled == self._remote_capture:
            return
        self._remote_capture = enabled
        if enabled:
            bounds = self.get_screen_bounds()
            self._park_x = float(bounds.left + bounds.width // 2)
            self._park_y = float(bounds.top + bounds.height // 2)
            if self._use_pyobjc:
                Quartz.CGAssociateMouseAndMouseCursorPosition(False)
                Quartz.CGWarpMouseCursorPosition((self._park_x, self._park_y))
            else:
                assert self._bridge is not None
                self._bridge.cg.CGAssociateMouseAndMouseCursorPosition(False)
                self._bridge.cg.CGWarpMouseCursorPosition(_CGPoint(self._park_x, self._park_y))
        else:
            if self._use_pyobjc:
                Quartz.CGAssociateMouseAndMouseCursorPosition(True)
            else:
                assert self._bridge is not None
                self._bridge.cg.CGAssociateMouseAndMouseCursorPosition(True)
            self._last_x, self._last_y = self.get_cursor_pos()

    def start_capture(self, callbacks: InputCallbacks) -> None:
        self._callbacks = callbacks
        self._last_x, self._last_y = self.get_cursor_pos()
        self._started.clear()
        self._thread = threading.Thread(target=self._tap_loop, name="MWB-MacTap", daemon=True)
        self._thread.start()
        self._started.wait(timeout=3.0)

    def stop_capture(self) -> None:
        self._remote_capture = False
        if self._use_pyobjc:
            Quartz.CGAssociateMouseAndMouseCursorPosition(True)
            if self._run_loop is not None:
                Quartz.CFRunLoopStop(self._run_loop)
        elif self._bridge is not None:
            self._bridge.cg.CGAssociateMouseAndMouseCursorPosition(True)
            if self._run_loop is not None:
                self._bridge.cf.CFRunLoopStop(self._run_loop)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _tap_loop(self) -> None:
        mask = (
            (1 << kCGEventMouseMoved)
            | (1 << kCGEventLeftMouseDragged)
            | (1 << kCGEventRightMouseDragged)
            | (1 << kCGEventOtherMouseDragged)
            | (1 << kCGEventLeftMouseDown)
            | (1 << kCGEventLeftMouseUp)
            | (1 << kCGEventRightMouseDown)
            | (1 << kCGEventRightMouseUp)
            | (1 << kCGEventOtherMouseDown)
            | (1 << kCGEventOtherMouseUp)
            | (1 << kCGEventScrollWheel)
            | (1 << kCGEventKeyDown)
            | (1 << kCGEventKeyUp)
            | (1 << kCGEventFlagsChanged)
        )

        if self._use_pyobjc:
            def callback(proxy, ev_type, event, refcon):
                if ev_type in (kCGEventTapDisabledByTimeout, kCGEventTapDisabledByUserInput):
                    if self._tap is not None:
                        Quartz.CGEventTapEnable(self._tap, True)
                    return event
                if Quartz.CGEventGetIntegerValueField(event, kCGEventSourceUserData) == INJECTED_MARKER:
                    return event
                if self._callbacks is None:
                    return event
                suppress = self._handle_event_pyobjc(ev_type, event)
                return None if suppress else event

            self._tap = Quartz.CGEventTapCreate(
                kCGHIDEventTap,
                kCGHeadInsertEventTap,
                kCGEventTapOptionDefault,
                mask,
                callback,
                None,
            )
            self._started.set()
            if self._tap is None:
                return
            source = Quartz.CFMachPortCreateRunLoopSource(None, self._tap, 0)
            self._run_loop = Quartz.CFRunLoopGetCurrent()
            Quartz.CFRunLoopAddSource(self._run_loop, source, Quartz.kCFRunLoopCommonModes)
            Quartz.CGEventTapEnable(self._tap, True)
            Quartz.CFRunLoopRun()
            return

        # ctypes CGEventTapCreate fallback
        assert self._bridge is not None
        br = self._bridge

        def c_callback(proxy, ev_type, event, refcon):
            if ev_type in (kCGEventTapDisabledByTimeout, kCGEventTapDisabledByUserInput):
                if self._tap is not None:
                    br.cg.CGEventTapEnable(self._tap, True)
                return event
            if br.cg.CGEventGetIntegerValueField(event, kCGEventSourceUserData) == INJECTED_MARKER:
                return event
            if self._callbacks is None:
                return event
            suppress = self._handle_event_ctypes(ev_type, event)
            return None if suppress else event

        self._tap_cb_ref = br.TAP_CALLBACK(c_callback)
        self._tap = br.cg.CGEventTapCreate(
            kCGHIDEventTap,
            kCGHeadInsertEventTap,
            kCGEventTapOptionDefault,
            mask,
            self._tap_cb_ref,
            None,
        )
        self._started.set()
        if not self._tap:
            return
        source = br.cf.CFMachPortCreateRunLoopSource(None, self._tap, 0)
        self._run_loop = br.cf.CFRunLoopGetCurrent()
        br.cf.CFRunLoopAddSource(self._run_loop, source, br.kCFRunLoopCommonModes)
        br.cg.CGEventTapEnable(self._tap, True)
        br.cf.CFRunLoopRun()

    def _handle_event_pyobjc(self, ev_type: int, event) -> bool:
        pt = Quartz.CGEventGetLocation(event)
        dx = int(Quartz.CGEventGetIntegerValueField(event, kCGMouseEventDeltaX))
        dy = int(Quartz.CGEventGetIntegerValueField(event, kCGMouseEventDeltaY))
        keycode = int(Quartz.CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode))
        flags = int(Quartz.CGEventGetFlags(event))
        sdy = int(Quartz.CGEventGetIntegerValueField(event, kCGScrollWheelEventDeltaAxis1))
        sdx = int(Quartz.CGEventGetIntegerValueField(event, kCGScrollWheelEventDeltaAxis2))
        return self._dispatch_event(ev_type, int(pt.x), int(pt.y), dx, dy, keycode, flags, sdx, sdy)

    def _handle_event_ctypes(self, ev_type: int, event) -> bool:
        assert self._bridge is not None
        cg = self._bridge.cg
        pt = cg.CGEventGetLocation(event)
        dx = int(cg.CGEventGetIntegerValueField(event, kCGMouseEventDeltaX))
        dy = int(cg.CGEventGetIntegerValueField(event, kCGMouseEventDeltaY))
        keycode = int(cg.CGEventGetIntegerValueField(event, kCGKeyboardEventKeycode))
        flags = int(cg.CGEventGetFlags(event))
        sdy = int(cg.CGEventGetIntegerValueField(event, kCGScrollWheelEventDeltaAxis1))
        sdx = int(cg.CGEventGetIntegerValueField(event, kCGScrollWheelEventDeltaAxis2))
        return self._dispatch_event(ev_type, int(pt.x), int(pt.y), dx, dy, keycode, flags, sdx, sdy)

    def _dispatch_event(
        self,
        ev_type: int,
        px: int,
        py: int,
        dx: int,
        dy: int,
        keycode: int,
        flags: int,
        scroll_dx: int,
        scroll_dy: int,
    ) -> bool:
        cb = self._callbacks
        if cb is None:
            return False

        if ev_type in (
            kCGEventMouseMoved,
            kCGEventLeftMouseDragged,
            kCGEventRightMouseDragged,
            kCGEventOtherMouseDragged,
        ):
            if self._remote_capture:
                if dx != 0 or dy != 0:
                    cb.on_mouse_move(px, py, dx, dy)
                return True
            self._last_x, self._last_y = px, py
            return cb.on_mouse_move(px, py, dx, dy)

        if ev_type in (kCGEventKeyDown, kCGEventKeyUp):
            is_down = ev_type == kCGEventKeyDown
            if (
                is_down
                and keycode in (0x73, 0x35)
                and (flags & kCGEventFlagMaskControl)
                and (flags & kCGEventFlagMaskAlternate)
            ):
                self._remote_capture = False
                cb.on_emergency_release()
                return True
            if not self._remote_capture:
                return False
            canonical = MAC_KEYCODE_TO_CANONICAL.get(keycode)
            return cb.on_key_event(canonical, is_down, keycode) if canonical else True

        if ev_type == kCGEventFlagsChanged:
            if not self._remote_capture:
                return False
            canonical = MAC_KEYCODE_TO_CANONICAL.get(keycode)
            if not canonical:
                return True
            mask_map = {
                "Shift_L": kCGEventFlagMaskShift,
                "Shift_R": kCGEventFlagMaskShift,
                "Control_L": kCGEventFlagMaskControl,
                "Control_R": kCGEventFlagMaskControl,
                "Alt_L": kCGEventFlagMaskAlternate,
                "Alt_R": kCGEventFlagMaskAlternate,
                "Super_L": kCGEventFlagMaskCommand,
                "Super_R": kCGEventFlagMaskCommand,
            }
            is_down = bool(flags & mask_map.get(canonical, 0))
            return cb.on_key_event(canonical, is_down, keycode)

        if not self._remote_capture:
            return False

        btn_map = {
            kCGEventLeftMouseDown: ("left", True),
            kCGEventLeftMouseUp: ("left", False),
            kCGEventRightMouseDown: ("right", True),
            kCGEventRightMouseUp: ("right", False),
            kCGEventOtherMouseDown: ("middle", True),
            kCGEventOtherMouseUp: ("middle", False),
        }
        if ev_type in btn_map:
            btn, down = btn_map[ev_type]
            return cb.on_mouse_button(btn, down)

        if ev_type == kCGEventScrollWheel:
            return cb.on_mouse_wheel(-scroll_dx * 40, scroll_dy * 40)

        return False

    def get_clipboard_sequence(self) -> int:
        if self._use_pyobjc:
            return int(NSPasteboard.generalPasteboard().changeCount())
        val = self.get_clipboard_text() or ""
        changed = False
        if val != self._clip_cache:
            self._clip_cache = val
            changed = True
        now = time.monotonic()
        if now - self._clip_last_osascript >= 1.2:
            self._clip_last_osascript = now
            files = tuple(self._get_clipboard_files_osascript())
            if files != self._clip_files_cache:
                self._clip_files_cache = files
                changed = True
        if changed:
            self._clip_seq += 1
        return self._clip_seq

    def get_clipboard_text(self) -> Optional[str]:
        if self._use_pyobjc:
            pb = NSPasteboard.generalPasteboard()
            val = pb.stringForType_(NSPasteboardTypeString)
            return str(val) if val is not None else None
        try:
            res = subprocess.run(
                ["pbpaste"], capture_output=True, text=True, timeout=0.5, check=False
            )
            return res.stdout if res.returncode == 0 else None
        except Exception:
            return None

    def set_clipboard_text(self, text: str) -> bool:
        if self._use_pyobjc:
            pb = NSPasteboard.generalPasteboard()
            pb.clearContents()
            return bool(pb.setString_forType_(text, NSPasteboardTypeString))
        try:
            res = subprocess.run(["pbcopy"], input=text, text=True, timeout=0.5, check=False)
            if res.returncode == 0:
                self._clip_cache = text
                self._clip_seq += 1
                return True
        except Exception:
            pass
        return False

    def _get_clipboard_files_osascript(self) -> List[str]:
        try:
            script = 'try\nset p to POSIX path of (the clipboard as «class furl»)\nreturn p\non error\nreturn ""\nend try'
            res = subprocess.run(
                ["osascript", "-e", script],
                capture_output=True,
                text=True,
                timeout=0.8,
                check=False,
            )
            if res.returncode == 0:
                p = res.stdout.strip()
                if p.startswith("/"):
                    return [p]
        except Exception:
            pass
        return []

    def get_clipboard_files(self) -> List[str]:
        if self._use_pyobjc:
            try:
                pb = NSPasteboard.generalPasteboard()
                paths: List[str] = []
                if NSURL is not None and NSPasteboardURLReadingFileURLsOnlyKey is not None:
                    opts = {NSPasteboardURLReadingFileURLsOnlyKey: True}
                    objs = pb.readObjectsForClasses_options_([NSURL], opts)
                    if objs:
                        for url in objs:
                            try:
                                if url.isFileURL():
                                    p = str(url.path())
                                    if p:
                                        paths.append(p)
                            except Exception:
                                continue
                        if paths:
                            return paths
                plist = pb.propertyListForType_("NSFilenamesPboardType")
                if plist:
                    return [str(p) for p in plist if p]
            except Exception:
                return []
            return []
        return self._get_clipboard_files_osascript()

    def set_clipboard_files(self, paths: List[str]) -> bool:
        clean = [p for p in paths if p]
        if not clean:
            return False
        if self._use_pyobjc and NSURL is not None:
            try:
                pb = NSPasteboard.generalPasteboard()
                pb.clearContents()
                urls = [NSURL.fileURLWithPath_(p) for p in clean]
                if pb.writeObjects_(urls):
                    return True
            except Exception:
                pass
        # Fallback via AppleScript (handles single or multiple POSIX file URLs)
        try:
            escaped = [p.replace("\\", "\\\\").replace('"', '\\"') for p in clean]
            if len(escaped) == 1:
                script = f'set the clipboard to POSIX file "{escaped[0]}"'
            else:
                items = ", ".join(f'POSIX file "{p}"' for p in escaped)
                script = f"set the clipboard to {{{items}}}"
            res = subprocess.run(["osascript", "-e", script], timeout=2.0, check=False)
            if res.returncode == 0:
                self._clip_files_cache = tuple(clean)
                self._clip_seq += 1
                return True
        except Exception:
            pass
        return False
