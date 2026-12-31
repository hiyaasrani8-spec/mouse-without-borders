"""Automated unit and localhost integration tests for Mouse Without Borders."""

from __future__ import annotations

import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import List, Optional, Tuple

from mwb.audio import AudioBridge, apply_pcm_volume
from mwb.config import AppConfig
from mwb.engine import MWBEngine, _safe_rel_path
from mwb.input_base import BaseInputBackend, InputCallbacks, ScreenBounds
from mwb.protocol import (
    decode_udp_audio,
    decode_udp_move,
    derive_keys,
    encode_udp_audio,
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
        self.clipboard_files: List[str] = []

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

    def get_clipboard_files(self) -> List[str]:
        return list(self.clipboard_files)

    def set_clipboard_files(self, paths: List[str]) -> bool:
        self.clipboard_files = list(paths)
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

    def test_udp_audio_packet_and_volume(self) -> None:
        import struct

        enc, mac = derive_keys("MWB-AUDIO")
        pcm = struct.pack("<hhhh", 1000, -1000, 20000, -20000)
        pkt = encode_udp_audio(enc, mac, seq=7, pcm_bytes=pcm)
        decoded = decode_udp_audio(enc, mac, pkt)
        self.assertIsNotNone(decoded)
        seq, out_pcm, flags = decoded  # type: ignore[misc]
        self.assertEqual((seq, out_pcm, flags), (7, pcm, 0))

        # Tamper check
        bad = bytearray(pkt)
        bad[12] ^= 0x55
        self.assertIsNone(decode_udp_audio(enc, mac, bytes(bad)))

        # Volume scaling & clamping
        self.assertEqual(apply_pcm_volume(pcm, 0.0), b"\x00" * len(pcm))
        self.assertEqual(apply_pcm_volume(pcm, 1.0), pcm)
        half = struct.unpack("<hhhh", apply_pcm_volume(pcm, 0.5))
        self.assertEqual(half, (500, -500, 10000, -10000))
        clamped = struct.unpack("<hhhh", apply_pcm_volume(pcm, 2.0))
        self.assertEqual(clamped, (2000, -2000, 32767, -32768))

    def test_audio_bridge_udp_loopback(self) -> None:
        enc, mac = derive_keys("MWB-BRIDGE")
        rx_port = _free_port(socket.SOCK_DGRAM)
        tx_port = _free_port(socket.SOCK_DGRAM)
        rx = AudioBridge(rx_port, enc, mac, receive_enabled=True, stream_enabled=False)
        tx = AudioBridge(tx_port, enc, mac, receive_enabled=False, stream_enabled=False)
        rx.start()
        tx.start()
        try:
            tx.set_target(("127.0.0.1", rx_port))
            tx._send_pcm(b"\x01\x00\xff\xff" * 240)
            deadline = time.time() + 2.0
            while time.time() < deadline and not rx.get_status()["receiving"]:
                time.sleep(0.02)
            self.assertTrue(rx.get_status()["receiving"])
        finally:
            tx.stop()
            rx.stop()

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
                audio_port=_free_port(socket.SOCK_DGRAM),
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
                audio_port=_free_port(socket.SOCK_DGRAM),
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

    def test_large_streaming_file_and_folder_copy_paste(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            dl_mac = Path(tmp) / "mac_dl"
            dl_win = Path(tmp) / "win_dl"
            src_dir = Path(tmp) / "src"
            dl_mac.mkdir()
            dl_win.mkdir()
            src_dir.mkdir()

            # 10 MB file (> 4 MB sliding window to exercise file_ack flow control)
            big_file = src_dir / "big_video.bin"
            pattern = (bytes(range(256)) * 4096)  # 1 MB exact
            with big_file.open("wb") as fh:
                for i in range(10):
                    fh.write(pattern)

            # Nested folder with multiple files and empty subdirectory
            proj_dir = src_dir / "MyProject"
            (proj_dir / "assets").mkdir(parents=True)
            (proj_dir / "empty_sub").mkdir(parents=True)
            (proj_dir / "readme.txt").write_text("Project info", encoding="utf-8")
            (proj_dir / "assets" / "layer.dat").write_bytes(b"LAYER-" + b"Z" * 200_000)

            win_cfg = AppConfig(
                machine_name="WIN-COPY",
                security_key="COPY-TEST-8888",
                tcp_port=_free_port(socket.SOCK_STREAM),
                udp_port=_free_port(socket.SOCK_DGRAM),
                audio_port=_free_port(socket.SOCK_DGRAM),
                machine_order=["WIN-COPY", "MAC-PASTE"],
                download_dir=str(dl_win),
                _config_path=str(Path(tmp) / "w.json"),
            )
            mac_cfg = AppConfig(
                machine_name="MAC-PASTE",
                security_key="COPY-TEST-8888",
                tcp_port=_free_port(socket.SOCK_STREAM),
                udp_port=_free_port(socket.SOCK_DGRAM),
                audio_port=_free_port(socket.SOCK_DGRAM),
                machine_order=["WIN-COPY", "MAC-PASTE"],
                download_dir=str(dl_mac),
                _config_path=str(Path(tmp) / "m.json"),
            )

            win_be = MockInputBackend("Windows")
            mac_be = MockInputBackend("macOS")
            win_eng = MWBEngine(win_cfg, backend=win_be, enable_discovery=False)
            mac_eng = MWBEngine(mac_cfg, backend=mac_be, enable_discovery=False)
            win_eng.start()
            mac_eng.start()
            try:
                win_eng.connect_to_ip("127.0.0.1", mac_cfg.tcp_port)
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    if any(p["name"] == "MAC-PASTE" and p["connected"] for p in win_eng.get_peers_snapshot()):
                        break
                    time.sleep(0.05)

                # Simulate Ctrl+C of 10 MB file on Windows -> auto-streams & sets Mac clipboard
                win_be.clipboard_files = [str(big_file)]
                win_be.clipboard_seq += 1

                deadline = time.time() + 15.0
                while time.time() < deadline and not mac_be.clipboard_files:
                    time.sleep(0.05)
                self.assertEqual(len(mac_be.clipboard_files), 1)
                mac_big = Path(mac_be.clipboard_files[0])
                self.assertTrue(mac_big.is_file())
                self.assertEqual(mac_big.stat().st_size, 10 * 1024 * 1024)
                self.assertEqual(mac_big.read_bytes(), big_file.read_bytes())

                # Verify anti-echo: Windows clipboard was NOT overwritten back
                time.sleep(0.5)
                self.assertEqual(win_be.clipboard_files, [str(big_file)])

                # Simulate Ctrl+C of nested folder on Windows -> pasted folder on Mac clipboard
                win_be.clipboard_files = [str(proj_dir)]
                win_be.clipboard_seq += 1

                deadline = time.time() + 10.0
                while time.time() < deadline:
                    if mac_be.clipboard_files and Path(mac_be.clipboard_files[0]).name == "MyProject":
                        break
                    time.sleep(0.05)
                mac_proj = Path(mac_be.clipboard_files[0])
                self.assertTrue(mac_proj.is_dir())
                self.assertEqual((mac_proj / "readme.txt").read_text(encoding="utf-8"), "Project info")
                self.assertEqual((mac_proj / "assets" / "layer.dat").read_bytes(), (proj_dir / "assets" / "layer.dat").read_bytes())
                self.assertTrue((mac_proj / "empty_sub").is_dir())
            finally:
                win_eng.stop()
                mac_eng.stop()

    def test_safe_rel_path_and_config_migration(self) -> None:
        self.assertIsNone(_safe_rel_path("../etc/passwd"))
        self.assertIsNone(_safe_rel_path("/abs/path"))
        self.assertIsNone(_safe_rel_path("C:/Windows/System32"))
        self.assertEqual(_safe_rel_path("Folder/sub/file.psd"), Path("Folder", "sub", "file.psd"))

        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            cfg_path.write_text(
                '{"machine_name":"PC","tcp_port":15101,"udp_port":15102,"manual_peers":{"Mac":{"ip":"1.2.3.4","tcp_port":15101,"udp_port":15102}}}',
                encoding="utf-8",
            )
            cfg = AppConfig.load(cfg_path)
            self.assertEqual(cfg.tcp_port, 25101)
            self.assertEqual(cfg.udp_port, 25102)
            self.assertEqual(cfg.manual_peers["Mac"]["tcp_port"], 25101)

    def test_win_dropfiles_payload(self) -> None:
        import ctypes, struct, sys

        if not sys.platform.startswith("win"):
            return
        from mwb.input_win import build_dropfiles_payload

        raw = build_dropfiles_payload([r"C:\test\a.mp4", r"C:\test\b.psd"])
        pfiles, px, py, fnc, fwide = struct.unpack_from("<Iiiii", raw, 0)
        self.assertEqual(pfiles, 20)
        self.assertEqual((px, py, fnc, fwide), (0, 0, 0, 1))
        decoded = raw[pfiles:].decode("utf-16-le")
        self.assertEqual(decoded, "C:\\test\\a.mp4\0C:\\test\\b.psd\0\0")


if __name__ == "__main__":
    unittest.main()
