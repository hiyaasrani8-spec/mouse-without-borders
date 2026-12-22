"""Automated unit and localhost integration tests for Mouse Without Borders."""

from __future__ import annotations

import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

from mwb.config import AppConfig
from mwb.engine import MWBEngine
from mwb.input_base import BaseInputBackend, InputCallbacks, ScreenBounds
from mwb.protocol import (
    decode_udp_move,
    derive_keys,
    encode_udp_move,
    open_packet,
    recv_tcp_frame,
    seal_packet,
    send_tcp_frame,
)


class MockInputBackend(BaseInputBackend):
    def __init__(self, name: str, width: int = 1920, height: int = 1080) -> None:
        self.platform_name = name
        self.bounds = ScreenBounds(0, 0, width, height)
        self.callbacks: Optional[InputCallbacks] = None
        self.remote_captured = False
        self.cursor_x = width // 2
        self.cursor_y = height // 2
        self.injected_buttons: List[Tuple[str, bool]] = []
        self.injected_keys: List[Tuple[str, bool, bool]] = []
        self.clipboard_seq = 1
        self.clipboard_text = ""

    def start_capture(self, callbacks: InputCallbacks) -> None:
        self.callbacks = callbacks

    def stop_capture(self) -> None:
        self.remote_captured = False

    def set_remote_capture(self, enabled: bool) -> None:
        self.remote_captured = enabled

    def get_screen_bounds(self) -> ScreenBounds:
        return self.bounds

    def get_cursor_pos(self) -> Tuple[int, int]:
        return self.cursor_x, self.cursor_y

    def set_cursor_pos(self, x: int, y: int) -> None:
        self.cursor_x = max(self.bounds.left, min(self.bounds.right - 1, x))
        self.cursor_y = max(self.bounds.top, min(self.bounds.bottom - 1, y))

    def move_cursor_delta(self, dx: int, dy: int) -> Tuple[int, int]:
        self.set_cursor_pos(self.cursor_x + dx, self.cursor_y + dy)
        return self.cursor_x, self.cursor_y

    def inject_mouse_button(self, button: str, is_down: bool) -> None:
        self.injected_buttons.append((button, is_down))

    def inject_mouse_wheel(self, wheel_x: int, wheel_y: int) -> None:
        pass

    def inject_key(self, canonical_key: str, is_down: bool, swap_ctrl_cmd: bool = True) -> None:
        self.injected_keys.append((canonical_key, is_down, swap_ctrl_cmd))

    def get_clipboard_sequence(self) -> int:
        return self.clipboard_seq

    def get_clipboard_text(self) -> Optional[str]:
        return self.clipboard_text

    def set_clipboard_text(self, text: str) -> bool:
        self.clipboard_text = text
        self.clipboard_seq += 1
        return True


def _free_port(sock_type: int) -> int:
    s = socket.socket(socket.AF_INET, sock_type)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class TestProtocolAndCrypto(unittest.TestCase):
    def test_seal_open_and_tamper_rejection(self) -> None:
        enc, mac = derive_keys("MWB-TEST-1234")
        pkt = seal_packet(enc, mac, b"hello world")
        self.assertEqual(open_packet(enc, mac, pkt), b"hello world")

        # Tamper 1 byte -> must fail HMAC
        bad = bytearray(pkt)
        bad[10] ^= 0xFF
        self.assertIsNone(open_packet(enc, mac, bytes(bad)))

        # Wrong key -> must fail
        enc2, mac2 = derive_keys("WRONG-KEY")
        self.assertIsNone(open_packet(enc2, mac2, pkt))

    def test_udp_mouse_packet_roundtrip(self) -> None:
        enc, mac = derive_keys("MWB-KEY")
        pkt = encode_udp_move(enc, mac, seq=42, dx=-18, dy=27, wheel_x=0, wheel_y=120)
        decoded = decode_udp_move(enc, mac, pkt)
        self.assertEqual(decoded, (1, 42, -18, 27, 0, 120, 0))

    def test_tcp_frame_roundtrip(self) -> None:
        enc, mac = derive_keys("MWB-TCP")
        a, b = socket.socketpair()
        try:
            send_tcp_frame(a, enc, mac, {"type": "hello", "name": "PC"}, b"\x01\x02\x03")
            msg, binary = recv_tcp_frame(b, enc, mac)
            self.assertEqual(msg, {"type": "hello", "name": "PC"})
            self.assertEqual(binary, b"\x01\x02\x03")
        finally:
            a.close()
            b.close()


class TestEngineIntegration(unittest.TestCase):
    def test_edge_cross_mouse_keys_clipboard_and_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_mac = Path(tmp) / "mac_dl"
            dl_win = Path(tmp) / "win_dl"
            dl_mac.mkdir()
            dl_win.mkdir()

            win_cfg = AppConfig(
                machine_name="WIN-LEFT",
                security_key="TEST-PAIR-9999",
                tcp_port=_free_port(socket.SOCK_STREAM),
                udp_port=_free_port(socket.SOCK_DGRAM),
                machine_order=["WIN-LEFT", "MAC-RIGHT"],
                mouse_speed=2.0,
                download_dir=str(dl_win),
                _config_path=str(Path(tmp) / "win_cfg.json"),
            )
            mac_cfg = AppConfig(
                machine_name="MAC-RIGHT",
                security_key="TEST-PAIR-9999",
                tcp_port=_free_port(socket.SOCK_STREAM),
                udp_port=_free_port(socket.SOCK_DGRAM),
                machine_order=["WIN-LEFT", "MAC-RIGHT"],
                mouse_speed=1.0,
                download_dir=str(dl_mac),
                _config_path=str(Path(tmp) / "mac_cfg.json"),
            )

            win_be = MockInputBackend("Windows", 1920, 1080)
            mac_be = MockInputBackend("macOS", 2560, 1440)

            received_files: List[Tuple[str, str]] = []
            win_engine = MWBEngine(win_cfg, backend=win_be, enable_discovery=False)
            mac_engine = MWBEngine(
                mac_cfg,
                backend=mac_be,
                on_file_received=lambda s, p: received_files.append((s, p)),
                enable_discovery=False,
            )

            win_engine.start()
            mac_engine.start()
            try:
                win_engine.connect_to_ip("127.0.0.1", mac_cfg.tcp_port)

                # Wait for TCP handshake
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    snaps = win_engine.get_peers_snapshot()
                    if any(p["name"] == "MAC-RIGHT" and p["connected"] for p in snaps):
                        break
                    time.sleep(0.05)
                self.assertEqual(win_engine.get_peers_snapshot()[1]["connected"], True)

                # 1. Cross right edge on Windows -> enters Mac
                assert win_be.callbacks is not None
                suppressed = win_be.callbacks.on_mouse_move(1919, 540, 5, 0)
                self.assertTrue(suppressed)
                self.assertEqual(win_engine.active_remote_target, "MAC-RIGHT")
                self.assertTrue(win_be.remote_captured)

                # Wait for enter_screen on Mac
                deadline = time.time() + 3.0
                while time.time() < deadline and mac_engine.controlled_by_peer != "WIN-LEFT":
                    time.sleep(0.02)
                self.assertEqual(mac_engine.controlled_by_peer, "WIN-LEFT")

                # 2. Send mouse delta (dx=10, dy=5) at 2.0x speed -> Mac moves +20, +10
                start_x, start_y = mac_be.get_cursor_pos()
                win_be.callbacks.on_mouse_move(960, 540, 10, 5)
                win_be.callbacks.on_mouse_button("left", True)
                win_be.callbacks.on_key_event("c", True, 67)

                deadline = time.time() + 3.0
                while time.time() < deadline:
                    if mac_be.injected_keys and mac_be.injected_buttons:
                        break
                    time.sleep(0.02)

                self.assertGreater(mac_be.cursor_x, start_x)
                self.assertGreater(mac_be.cursor_y, start_y)
                self.assertIn(("left", True), mac_be.injected_buttons)
                self.assertIn(("c", True, True), mac_be.injected_keys)

                # 3. Return across Mac's left edge after cooldown
                time.sleep(0.18)
                win_be.callbacks.on_mouse_move(960, 540, -100, 0)
                deadline = time.time() + 3.0
                while time.time() < deadline and win_engine.active_remote_target is not None:
                    time.sleep(0.02)
                self.assertIsNone(win_engine.active_remote_target)
                self.assertFalse(win_be.remote_captured)

                # 4. Clipboard sync
                win_be.clipboard_text = "Hello from Windows!"
                win_be.clipboard_seq += 1
                deadline = time.time() + 3.0
                while time.time() < deadline and mac_be.clipboard_text != "Hello from Windows!":
                    time.sleep(0.05)
                self.assertEqual(mac_be.clipboard_text, "Hello from Windows!")

                # 5. File transfer
                sample = Path(tmp) / "design_asset.txt"
                sample.write_bytes(b"PSD-HEADER-" + b"X" * 5000)
                win_engine.send_file_to_peer("MAC-RIGHT", str(sample))
                deadline = time.time() + 5.0
                while time.time() < deadline and not received_files:
                    time.sleep(0.05)
                self.assertEqual(len(received_files), 1)
                self.assertEqual(Path(received_files[0][1]).read_bytes(), sample.read_bytes())
            finally:
                win_engine.stop()
                mac_engine.stop()


if __name__ == "__main__":
    unittest.main()
