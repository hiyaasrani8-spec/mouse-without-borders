"""Low-latency encrypted UDP audio bridge (Mac system audio -> Windows headphones)."""

from __future__ import annotations

import array
import ctypes
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from typing import Callable, Optional, Tuple

from .protocol import (
    AUDIO_CHANNELS,
    AUDIO_FRAME_BYTES,
    AUDIO_SAMPLE_RATE,
    DEFAULT_AUDIO_PORT,
    decode_udp_audio,
    encode_udp_audio,
)

try:
    import audioop  # type: ignore[import-not-found]
except ImportError:
    audioop = None

try:
    import sounddevice as sd  # type: ignore[import-not-found]
except ImportError:
    sd = None

# Virtual loopback keywords (preferred order)
LOOPBACK_KEYWORDS = ("blackhole 2ch", "blackhole", "soundflower", "loopback", "vb-cable", "cable output")

# Windows waveOut buffering: 16 slots * 20ms (3840B) = 320ms ring capacity, ~40-60ms target cushion
WIN_BUFFER_BYTES = AUDIO_FRAME_BYTES * 4  # 3840 bytes = 20ms stereo 48kHz s16le
WIN_NUM_BUFFERS = 16
MAX_JITTER_PACKETS = 32  # ~160ms max queued; drop oldest if network stalls


def apply_pcm_volume(pcm: bytes, gain: float) -> bytes:
    """Scale signed 16-bit little-endian PCM amplitude with clamping."""
    if gain <= 0.001:
        return b"\x00" * len(pcm)
    if abs(gain - 1.0) < 0.01:
        return pcm
    gain = max(0.0, min(2.0, float(gain)))
    if audioop is not None:
        return audioop.mul(pcm, 2, gain)
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    for i, val in enumerate(samples):
        scaled = int(val * gain)
        if scaled > 32767:
            scaled = 32767
        elif scaled < -32768:
            scaled = -32768
        samples[i] = scaled
    return samples.tobytes()


def find_ffmpeg() -> Optional[str]:
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in ("/usr/local/bin/ffmpeg", "/opt/homebrew/bin/ffmpeg", "/usr/bin/ffmpeg"):
        if shutil.which(candidate):
            return candidate
        try:
            import os

            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        except OSError:
            pass
    return None


def detect_mac_avfoundation_audio_device(ffmpeg_path: str, preferred: str = "") -> Optional[Tuple[str, str]]:
    """Return (index_str, device_name) for the preferred or virtual loopback audio input."""
    try:
        res = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        output = res.stderr + "\n" + res.stdout
    except Exception:
        return None

    devices: list[Tuple[str, str]] = []
    in_audio = False
    for line in output.splitlines():
        if "AVFoundation audio devices" in line:
            in_audio = True
            continue
        if "AVFoundation video devices" in line:
            in_audio = False
            continue
        if in_audio:
            m = re.search(r"\[(\d+)\]\s+(.+)$", line)
            if m:
                devices.append((m.group(1).strip(), m.group(2).strip()))

    if not devices:
        return None
    if preferred:
        pref_l = preferred.lower()
        for idx, name in devices:
            if pref_l in name.lower() or idx == preferred:
                return idx, name
    for kw in LOOPBACK_KEYWORDS:
        for idx, name in devices:
            if kw in name.lower():
                return idx, name
    return None


def detect_sounddevice_input(preferred: str = "") -> Optional[Tuple[int, str]]:
    """Return (device_index, device_name) for a loopback input using sounddevice."""
    if sd is None:
        return None
    try:
        devs = sd.query_devices()
    except Exception:
        return None
    candidates: list[Tuple[int, str]] = []
    for i, d in enumerate(devs):
        if int(d.get("max_input_channels", 0)) >= 2:
            candidates.append((i, str(d.get("name", ""))))
    if preferred:
        pref_l = preferred.lower()
        for idx, name in candidates:
            if pref_l in name.lower():
                return idx, name
    for kw in LOOPBACK_KEYWORDS:
        for idx, name in candidates:
            if kw in name.lower():
                return idx, name
    return None


class WindowsWaveOutPlayer:
    """Zero-dependency native Win32 waveOut stereo 48kHz PCM player."""

    def __init__(self) -> None:
        from ctypes import wintypes

        self._wintypes = wintypes
        self.winmm = ctypes.windll.winmm
        self._WAVE_FORMAT_PCM = 1
        self._WAVE_MAPPER = 0xFFFFFFFF
        self._WHDR_DONE = 0x00000001

        class WAVEFORMATEX(ctypes.Structure):
            _fields_ = [
                ("wFormatTag", wintypes.WORD),
                ("nChannels", wintypes.WORD),
                ("nSamplesPerSec", wintypes.DWORD),
                ("nAvgBytesPerSec", wintypes.DWORD),
                ("nBlockAlign", wintypes.WORD),
                ("wBitsPerSample", wintypes.WORD),
                ("cbSize", wintypes.WORD),
            ]

        class WAVEHDR(ctypes.Structure):
            pass

        WAVEHDR._fields_ = [
            ("lpData", ctypes.c_char_p),
            ("dwBufferLength", wintypes.DWORD),
            ("dwBytesRecorded", wintypes.DWORD),
            ("dwUser", ctypes.c_size_t),
            ("dwFlags", wintypes.DWORD),
            ("dwLoops", wintypes.DWORD),
            ("lpNext", ctypes.POINTER(WAVEHDR)),
            ("reserved", ctypes.c_size_t),
        ]

        self._WAVEFORMATEX = WAVEFORMATEX
        self._WAVEHDR = WAVEHDR

        self.winmm.waveOutOpen.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.UINT,
            ctypes.POINTER(WAVEFORMATEX),
            ctypes.c_size_t,
            ctypes.c_size_t,
            wintypes.DWORD,
        ]
        self.winmm.waveOutOpen.restype = wintypes.UINT
        self.winmm.waveOutPrepareHeader.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(WAVEHDR),
            wintypes.UINT,
        ]
        self.winmm.waveOutPrepareHeader.restype = wintypes.UINT
        self.winmm.waveOutUnprepareHeader.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(WAVEHDR),
            wintypes.UINT,
        ]
        self.winmm.waveOutUnprepareHeader.restype = wintypes.UINT
        self.winmm.waveOutWrite.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(WAVEHDR),
            wintypes.UINT,
        ]
        self.winmm.waveOutWrite.restype = wintypes.UINT
        self.winmm.waveOutReset.argtypes = [wintypes.HANDLE]
        self.winmm.waveOutReset.restype = wintypes.UINT
        self.winmm.waveOutClose.argtypes = [wintypes.HANDLE]
        self.winmm.waveOutClose.restype = wintypes.UINT

        self._hwo = wintypes.HANDLE()
        self._opened = False
        self._bufs: list[ctypes.Array] = []
        self._hdrs: list[object] = []
        self._in_use: list[bool] = []
        self._lock = threading.Lock()

    def open(self) -> Tuple[bool, str]:
        with self._lock:
            if self._opened:
                return True, "OK"
            if self.winmm.waveOutGetNumDevs() <= 0:
                return False, "No audio output device (headphones/speakers) found."
            block_align = AUDIO_CHANNELS * 2
            wfx = self._WAVEFORMATEX(
                self._WAVE_FORMAT_PCM,
                AUDIO_CHANNELS,
                AUDIO_SAMPLE_RATE,
                AUDIO_SAMPLE_RATE * block_align,
                block_align,
                16,
                0,
            )
            res = self.winmm.waveOutOpen(
                ctypes.byref(self._hwo),
                self._WAVE_MAPPER,
                ctypes.byref(wfx),
                0,
                0,
                0,
            )
            if res != 0:
                return False, f"waveOutOpen failed (code {res})"
            self._bufs = [ctypes.create_string_buffer(WIN_BUFFER_BYTES) for _ in range(WIN_NUM_BUFFERS)]
            self._hdrs = [self._WAVEHDR() for _ in range(WIN_NUM_BUFFERS)]
            self._in_use = [False] * WIN_NUM_BUFFERS
            self._opened = True
            return True, "OK"

    def write(self, pcm: bytes) -> None:
        if not pcm:
            return
        with self._lock:
            if not self._opened:
                return
            # Reclaim completed buffers
            slot = -1
            for i in range(WIN_NUM_BUFFERS):
                hdr = self._hdrs[i]
                if self._in_use[i] and (hdr.dwFlags & self._WHDR_DONE):  # type: ignore[attr-defined]
                    self.winmm.waveOutUnprepareHeader(
                        self._hwo, ctypes.byref(hdr), ctypes.sizeof(self._WAVEHDR)
                    )
                    self._in_use[i] = False
                if not self._in_use[i] and slot == -1:
                    slot = i
            if slot == -1:
                return  # Ring full; drop chunk to avoid runaway latency

            data = pcm[:WIN_BUFFER_BYTES]
            buf = self._bufs[slot]
            hdr = self._hdrs[slot]
            ctypes.memmove(buf, data, len(data))
            hdr.lpData = ctypes.cast(buf, ctypes.c_char_p)  # type: ignore[attr-defined]
            hdr.dwBufferLength = len(data)  # type: ignore[attr-defined]
            hdr.dwFlags = 0  # type: ignore[attr-defined]
            hdr.dwLoops = 0  # type: ignore[attr-defined]
            if (
                self.winmm.waveOutPrepareHeader(
                    self._hwo, ctypes.byref(hdr), ctypes.sizeof(self._WAVEHDR)
                )
                == 0
            ):
                if (
                    self.winmm.waveOutWrite(
                        self._hwo, ctypes.byref(hdr), ctypes.sizeof(self._WAVEHDR)
                    )
                    == 0
                ):
                    self._in_use[slot] = True
                else:
                    self.winmm.waveOutUnprepareHeader(
                        self._hwo, ctypes.byref(hdr), ctypes.sizeof(self._WAVEHDR)
                    )

    def close(self) -> None:
        with self._lock:
            if not self._opened:
                return
            try:
                self.winmm.waveOutReset(self._hwo)
            except Exception:
                pass
            for i in range(WIN_NUM_BUFFERS):
                if self._in_use[i]:
                    try:
                        self.winmm.waveOutUnprepareHeader(
                            self._hwo, ctypes.byref(self._hdrs[i]), ctypes.sizeof(self._WAVEHDR)
                        )
                    except Exception:
                        pass
                    self._in_use[i] = False
            try:
                self.winmm.waveOutClose(self._hwo)
            except Exception:
                pass
            self._opened = False


class AudioBridge:
    """Manages encrypted UDP audio receiving (headphones) and sending (Mac loopback)."""

    def __init__(
        self,
        audio_port: int,
        enc_key: bytes,
        mac_key: bytes,
        receive_enabled: bool = True,
        stream_enabled: bool = False,
        volume: float = 1.0,
        preferred_device: str = "",
        on_log: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.audio_port = audio_port
        self._enc_key = enc_key
        self._mac_key = mac_key
        self.receive_enabled = receive_enabled
        self.stream_enabled = stream_enabled
        self.volume = volume
        self.preferred_device = preferred_device
        self.on_log = on_log or (lambda msg: None)

        self._running = False
        self._stop = threading.Event()
        self._udp_sock: Optional[socket.socket] = None
        self._player: Optional[WindowsWaveOutPlayer] = None
        self._pcm_queue: "queue.Queue[bytes]" = queue.Queue(maxsize=MAX_JITTER_PACKETS)

        # Target peer for outgoing audio stream (e.g., Windows PC IP:25103)
        self._target_lock = threading.Lock()
        self._target: Optional[Tuple[str, int]] = None
        self._sender_stop = threading.Event()
        self._sender_thread: Optional[threading.Thread] = None
        self._ffmpeg_proc: Optional[subprocess.Popen] = None

        # Stats
        self._seq = 0
        self._last_rx_time = 0.0
        self._last_tx_time = 0.0
        self._rx_bytes_window = 0
        self._tx_bytes_window = 0
        self._window_start = time.monotonic()
        self._rx_kbps = 0
        self._tx_kbps = 0
        self._last_error = ""
        self._capture_backend = ""

    def update_keys(self, enc_key: bytes, mac_key: bytes) -> None:
        self._enc_key = enc_key
        self._mac_key = mac_key

    def set_volume(self, volume: float) -> None:
        self.volume = max(0.0, min(2.0, float(volume)))

    def set_receive_enabled(self, enabled: bool) -> None:
        self.receive_enabled = bool(enabled)
        if not enabled:
            while not self._pcm_queue.empty():
                try:
                    self._pcm_queue.get_nowait()
                except queue.Empty:
                    break

    def set_target(self, target: Optional[Tuple[str, int]]) -> None:
        with self._target_lock:
            self._target = target
        self._sync_sender_state()

    def set_stream_enabled(self, enabled: bool) -> None:
        self.stream_enabled = bool(enabled)
        self._sync_sender_state()

    def get_status(self) -> dict:
        now = time.monotonic()
        elapsed = now - self._window_start
        if elapsed >= 1.0:
            self._rx_kbps = int((self._rx_bytes_window * 8) / (elapsed * 1000))
            self._tx_kbps = int((self._tx_bytes_window * 8) / (elapsed * 1000))
            self._rx_bytes_window = 0
            self._tx_bytes_window = 0
            self._window_start = now
        receiving = self.receive_enabled and (now - self._last_rx_time) < 1.2
        streaming = self.stream_enabled and (now - self._last_tx_time) < 1.2
        return {
            "receiving": receiving,
            "streaming": streaming,
            "rx_kbps": self._rx_kbps if receiving else 0,
            "tx_kbps": self._tx_kbps if streaming else 0,
            "error": self._last_error,
            "backend": self._capture_backend,
            "volume": self.volume,
            "receive_enabled": self.receive_enabled,
            "stream_enabled": self.stream_enabled,
        }

    def start(self) -> None:
        if self._running:
            return
        self._stop.clear()
        try:
            self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self._udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._udp_sock.bind(("0.0.0.0", self.audio_port))
            self._udp_sock.settimeout(0.5)
        except OSError as exc:
            self._last_error = f"Audio UDP bind failed ({self.audio_port}): {exc}"
            self.on_log(self._last_error)
            return

        if sys.platform.startswith("win"):
            player = WindowsWaveOutPlayer()
            ok, msg = player.open()
            if ok:
                self._player = player
            else:
                self._last_error = msg
                self.on_log(f"Audio output warning: {msg}")

        self._running = True
        threading.Thread(target=self._recv_loop, name="MWB-Audio-Recv", daemon=True).start()
        if self._player is not None:
            threading.Thread(target=self._play_loop, name="MWB-Audio-Play", daemon=True).start()
        self._sync_sender_state()

    def stop(self) -> None:
        self._running = False
        self._stop.set()
        self._stop_sender()
        if self._udp_sock:
            try:
                self._udp_sock.close()
            except OSError:
                pass
            self._udp_sock = None
        if self._player:
            self._player.close()
            self._player = None

    def _recv_loop(self) -> None:
        while not self._stop.is_set() and self._udp_sock:
            try:
                pkt, _addr = self._udp_sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not self.receive_enabled:
                continue
            decoded = decode_udp_audio(self._enc_key, self._mac_key, pkt)
            if decoded is None:
                continue
            _seq, pcm, _flags = decoded
            if not pcm:
                continue
            self._last_rx_time = time.monotonic()
            self._rx_bytes_window += len(pcm)
            try:
                self._pcm_queue.put_nowait(pcm)
            except queue.Full:
                # Drop oldest frame to keep latency low
                try:
                    self._pcm_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._pcm_queue.put_nowait(pcm)
                except queue.Full:
                    pass

    def _play_loop(self) -> None:
        assert self._player is not None
        acc = bytearray()
        while not self._stop.is_set():
            try:
                chunk = self._pcm_queue.get(timeout=0.2)
            except queue.Empty:
                if acc:
                    self._player.write(apply_pcm_volume(bytes(acc), self.volume))
                    acc.clear()
                continue
            acc.extend(chunk)
            while len(acc) >= WIN_BUFFER_BYTES:
                frame = bytes(acc[:WIN_BUFFER_BYTES])
                del acc[:WIN_BUFFER_BYTES]
                self._player.write(apply_pcm_volume(frame, self.volume))

    def _sync_sender_state(self) -> None:
        with self._target_lock:
            has_target = self._target is not None
        should_send = self._running and self.stream_enabled and has_target
        if should_send:
            if not (self._sender_thread and self._sender_thread.is_alive()):
                self._sender_stop.clear()
                self._sender_thread = threading.Thread(
                    target=self._sender_loop, name="MWB-Audio-Send", daemon=True
                )
                self._sender_thread.start()
        else:
            self._stop_sender()

    def _stop_sender(self) -> None:
        self._sender_stop.set()
        proc = self._ffmpeg_proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
            self._ffmpeg_proc = None
        if self._sender_thread and self._sender_thread.is_alive():
            self._sender_thread.join(timeout=1.5)
        self._sender_thread = None

    def _send_pcm(self, pcm: bytes) -> None:
        with self._target_lock:
            target = self._target
        if not target or not self._udp_sock or not pcm:
            return
        self._seq = (self._seq + 1) & 0xFFFFFFFF
        pkt = encode_udp_audio(self._enc_key, self._mac_key, self._seq, pcm)
        try:
            self._udp_sock.sendto(pkt, target)
            self._last_tx_time = time.monotonic()
            self._tx_bytes_window += len(pcm)
        except OSError:
            pass

    def _sender_loop(self) -> None:
        self._last_error = ""
        # 1. Prefer ffmpeg avfoundation on macOS (zero Python audio deps inside PyInstaller DMG)
        if sys.platform == "darwin":
            ffmpeg = find_ffmpeg()
            if ffmpeg:
                found = detect_mac_avfoundation_audio_device(ffmpeg, self.preferred_device)
                if found:
                    dev_idx, dev_name = found
                    self._capture_backend = f"ffmpeg ({dev_name})"
                    self.on_log(f"Streaming Mac audio from '{dev_name}'...")
                    self._run_ffmpeg_capture(ffmpeg, f":{dev_idx}")
                    return
                self._last_error = "BlackHole 2ch not found. Run: brew install --cask blackhole-2ch (then restart Mac)."
                self.on_log(f"AUDIO: {self._last_error}")
                return

        # 2. Fallback to sounddevice if available
        sd_dev = detect_sounddevice_input(self.preferred_device)
        if sd is not None and sd_dev is not None:
            dev_idx, dev_name = sd_dev
            self._capture_backend = f"sounddevice ({dev_name})"
            self.on_log(f"Streaming audio from '{dev_name}'...")
            self._run_sounddevice_capture(dev_idx)
            return

        if sys.platform == "darwin":
            self._last_error = "Install on Mac: brew install --cask blackhole-2ch && brew install ffmpeg"
        else:
            self._last_error = "No loopback audio device (BlackHole/VB-Cable) found."
        self.on_log(f"AUDIO: {self._last_error}")

    def _run_ffmpeg_capture(self, ffmpeg_path: str, input_spec: str) -> None:
        cmd = [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "avfoundation",
            "-i",
            input_spec,
            "-ac",
            str(AUDIO_CHANNELS),
            "-ar",
            str(AUDIO_SAMPLE_RATE),
            "-f",
            "s16le",
            "pipe:1",
        ]
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=AUDIO_FRAME_BYTES * 2,
            )
            self._ffmpeg_proc = proc
            assert proc.stdout is not None
            while not self._sender_stop.is_set() and not self._stop.is_set():
                chunk = proc.stdout.read(AUDIO_FRAME_BYTES)
                if not chunk:
                    break
                self._send_pcm(chunk)
        except Exception as exc:
            self._last_error = f"Audio capture error: {exc}"
            self.on_log(self._last_error)
        finally:
            if self._ffmpeg_proc:
                try:
                    self._ffmpeg_proc.terminate()
                except Exception:
                    pass
                self._ffmpeg_proc = None

    def _run_sounddevice_capture(self, device_index: int) -> None:
        assert sd is not None
        frames_per_pkt = AUDIO_FRAME_BYTES // (AUDIO_CHANNELS * 2)

        def callback(indata, frames, time_info, status):
            if self._sender_stop.is_set():
                raise sd.CallbackStop()
            self._send_pcm(bytes(indata))

        try:
            with sd.RawInputStream(
                samplerate=AUDIO_SAMPLE_RATE,
                blocksize=frames_per_pkt,
                device=device_index,
                channels=AUDIO_CHANNELS,
                dtype="int16",
                callback=callback,
            ):
                while not self._sender_stop.is_set() and not self._stop.is_set():
                    self._sender_stop.wait(0.2)
        except Exception as exc:
            self._last_error = f"sounddevice capture error: {exc}"
            self.on_log(self._last_error)
