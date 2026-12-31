"""Network protocol, lightweight authenticated encryption, and LAN discovery."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

DISCOVERY_PORT = 25100
DEFAULT_TCP_PORT = 25101
DEFAULT_UDP_PORT = 25102
DEFAULT_AUDIO_PORT = 25103

AUDIO_MAGIC = b"MA"
AUDIO_SAMPLE_RATE = 48000
AUDIO_CHANNELS = 2
AUDIO_FRAME_BYTES = 960  # 240 stereo int16 frames = 5ms @ 48kHz (single MTU packet)
AUDIO_HEADER_FMT = "!2sIB"
AUDIO_HEADER_SIZE = struct.calcsize(AUDIO_HEADER_FMT)

# Binary UDP mouse packet:
# magic(2B='MW') + msg_type(1B) + seq(4B uint32) + dx(2B int16) + dy(2B int16) + wheel_x(2B int16) + wheel_y(2B int16) + flags(1B)
# Total plaintext = 16 bytes
UDP_MAGIC = b"MW"
UDP_MSG_MOVE = 1
UDP_MSG_WHEEL = 2
UDP_MSG_KEEPALIVE = 3
UDP_HEADER_FMT = "!2sBIhhhhB"
UDP_PLAINTEXT_SIZE = struct.calcsize(UDP_HEADER_FMT)
UDP_NONCE_SIZE = 8
UDP_TAG_SIZE = 16
UDP_PACKET_SIZE = UDP_NONCE_SIZE + UDP_PLAINTEXT_SIZE + UDP_TAG_SIZE


def derive_keys(security_key: str) -> Tuple[bytes, bytes]:
    """Derive 32-byte encryption and authentication keys from a shared security key."""
    raw = security_key.strip().encode("utf-8")
    enc_key = hashlib.sha256(b"mwb-enc-v1:" + raw).digest()
    mac_key = hashlib.sha256(b"mwb-mac-v1:" + raw).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    """Fast C-accelerated SHAKE-128 keystream using Python stdlib (no external deps)."""
    return hashlib.shake_128(enc_key + nonce).digest(length)


def _xor_bytes(a: bytes, b: bytes) -> bytes:
    # Fast little-endian integer XOR for short and multi-MB payloads
    ia = int.from_bytes(a, "little")
    ib = int.from_bytes(b, "little")
    return (ia ^ ib).to_bytes(len(a), "little")


def seal_packet(enc_key: bytes, mac_key: bytes, plaintext: bytes) -> bytes:
    """Encrypt and authenticate a payload: nonce(8) + ciphertext + hmac_tag(16)."""
    nonce = os.urandom(UDP_NONCE_SIZE)
    if plaintext:
        stream = _keystream(enc_key, nonce, len(plaintext))
        ct = _xor_bytes(plaintext, stream)
    else:
        ct = b""
    tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()[:UDP_TAG_SIZE]
    return nonce + ct + tag


def open_packet(enc_key: bytes, mac_key: bytes, packet: bytes) -> Optional[bytes]:
    """Verify HMAC and decrypt payload; returns None if invalid."""
    if len(packet) < UDP_NONCE_SIZE + UDP_TAG_SIZE:
        return None
    nonce = packet[:UDP_NONCE_SIZE]
    tag = packet[-UDP_TAG_SIZE:]
    ct = packet[UDP_NONCE_SIZE:-UDP_TAG_SIZE]
    expected = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()[:UDP_TAG_SIZE]
    if not hmac.compare_digest(tag, expected):
        return None
    if not ct:
        return b""
    stream = _keystream(enc_key, nonce, len(ct))
    return _xor_bytes(ct, stream)


def encode_udp_move(
    enc_key: bytes,
    mac_key: bytes,
    seq: int,
    dx: int,
    dy: int,
    wheel_x: int = 0,
    wheel_y: int = 0,
    msg_type: int = UDP_MSG_MOVE,
    flags: int = 0,
) -> bytes:
    """Pack and seal a compact UDP mouse movement or wheel packet."""
    dx = max(-32767, min(32767, int(dx)))
    dy = max(-32767, min(32767, int(dy)))
    wheel_x = max(-32767, min(32767, int(wheel_x)))
    wheel_y = max(-32767, min(32767, int(wheel_y)))
    payload = struct.pack(
        UDP_HEADER_FMT,
        UDP_MAGIC,
        msg_type,
        seq & 0xFFFFFFFF,
        dx,
        dy,
        wheel_x,
        wheel_y,
        flags & 0xFF,
    )
    return seal_packet(enc_key, mac_key, payload)


def decode_udp_move(
    enc_key: bytes, mac_key: bytes, packet: bytes
) -> Optional[Tuple[int, int, int, int, int, int, int]]:
    """Decrypt and unpack UDP mouse packet -> (msg_type, seq, dx, dy, wheel_x, wheel_y, flags)."""
    if len(packet) != UDP_PACKET_SIZE:
        return None
    plain = open_packet(enc_key, mac_key, packet)
    if plain is None or len(plain) != UDP_PLAINTEXT_SIZE:
        return None
    magic, msg_type, seq, dx, dy, wheel_x, wheel_y, flags = struct.unpack(UDP_HEADER_FMT, plain)
    if magic != UDP_MAGIC:
        return None
    return msg_type, seq, dx, dy, wheel_x, wheel_y, flags


def encode_udp_audio(
    enc_key: bytes, mac_key: bytes, seq: int, pcm_bytes: bytes, flags: int = 0
) -> bytes:
    """Pack and seal a low-latency UDP stereo PCM audio frame."""
    header = struct.pack(AUDIO_HEADER_FMT, AUDIO_MAGIC, seq & 0xFFFFFFFF, flags & 0xFF)
    return seal_packet(enc_key, mac_key, header + pcm_bytes)


def decode_udp_audio(
    enc_key: bytes, mac_key: bytes, packet: bytes
) -> Optional[Tuple[int, bytes, int]]:
    """Decrypt and unpack UDP audio packet -> (seq, pcm_bytes, flags)."""
    if len(packet) < UDP_NONCE_SIZE + AUDIO_HEADER_SIZE + UDP_TAG_SIZE:
        return None
    plain = open_packet(enc_key, mac_key, packet)
    if plain is None or len(plain) <= AUDIO_HEADER_SIZE:
        return None
    magic, seq, flags = struct.unpack(AUDIO_HEADER_FMT, plain[:AUDIO_HEADER_SIZE])
    if magic != AUDIO_MAGIC:
        return None
    return seq, plain[AUDIO_HEADER_SIZE:], flags


def send_tcp_frame(sock: socket.socket, enc_key: bytes, mac_key: bytes, message: dict, binary: bytes = b"") -> None:
    """Send a length-prefixed encrypted JSON(+optional binary) frame over TCP."""
    header_json = json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    body = struct.pack("!I", len(header_json)) + header_json + binary
    sealed = seal_packet(enc_key, mac_key, body)
    sock.sendall(struct.pack("!I", len(sealed)) + sealed)


def _recv_exact(sock: socket.socket, n: int) -> Optional[bytes]:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def recv_tcp_frame(
    sock: socket.socket, enc_key: bytes, mac_key: bytes, max_bytes: int = 128 * 1024 * 1024
) -> Optional[Tuple[dict, bytes]]:
    """Receive and decrypt a TCP frame -> (message_dict, binary_payload)."""
    raw_len = _recv_exact(sock, 4)
    if raw_len is None:
        return None
    (frame_len,) = struct.unpack("!I", raw_len)
    if frame_len <= 0 or frame_len > max_bytes:
        raise ValueError(f"Invalid frame size: {frame_len}")
    sealed = _recv_exact(sock, frame_len)
    if sealed is None:
        return None
    body = open_packet(enc_key, mac_key, sealed)
    if body is None or len(body) < 4:
        raise ValueError("Authentication failed (security key mismatch or corrupted frame)")
    (json_len,) = struct.unpack("!I", body[:4])
    if 4 + json_len > len(body):
        raise ValueError("Malformed frame header length")
    msg = json.loads(body[4 : 4 + json_len].decode("utf-8"))
    binary = body[4 + json_len :]
    return msg, binary


def get_local_ip() -> str:
    """Determine primary LAN IP address without sending external traffic."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("10.255.255.255", 1))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


@dataclass
class DiscoveredPeer:
    name: str
    ip: str
    tcp_port: int
    udp_port: int
    platform: str
    last_seen: float


class LanDiscovery:
    """UDP broadcast beacon so peers on the same Wi-Fi/LAN find each other automatically."""

    def __init__(
        self,
        machine_name: str,
        platform_name: str,
        tcp_port: int,
        udp_port: int,
        security_key: str,
        on_peer: Callable[[DiscoveredPeer], None],
    ) -> None:
        self.machine_name = machine_name
        self.platform_name = platform_name
        self.tcp_port = tcp_port
        self.udp_port = udp_port
        self.on_peer = on_peer
        self._key_tag = ""
        self.update_security_key(security_key)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def update_security_key(self, security_key: str) -> None:
        # Share only a salted hash prefix in discovery beacons, never the raw key
        self._key_tag = hashlib.sha256(
            b"mwb-discover:" + security_key.strip().encode("utf-8")
        ).hexdigest()[:12]

    def start(self) -> None:
        self._stop.clear()
        t_recv = threading.Thread(target=self._listen_loop, name="MWB-Discovery-Recv", daemon=True)
        t_send = threading.Thread(target=self._broadcast_loop, name="MWB-Discovery-Send", daemon=True)
        t_recv.start()
        t_send.start()
        self._threads = [t_recv, t_send]

    def stop(self) -> None:
        self._stop.set()

    def _listen_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.bind(("", DISCOVERY_PORT))
            sock.settimeout(1.0)
            while not self._stop.is_set():
                try:
                    data, addr = sock.recvfrom(2048)
                except socket.timeout:
                    continue
                except OSError:
                    break
                try:
                    info = json.loads(data.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    continue
                if info.get("magic") != "MWB_HELLO":
                    continue
                name = str(info.get("name", ""))
                if not name or name == self.machine_name:
                    continue
                if info.get("key_tag") != self._key_tag:
                    continue
                peer = DiscoveredPeer(
                    name=name,
                    ip=addr[0],
                    tcp_port=int(info.get("tcp_port", DEFAULT_TCP_PORT)),
                    udp_port=int(info.get("udp_port", DEFAULT_UDP_PORT)),
                    platform=str(info.get("platform", "unknown")),
                    last_seen=time.time(),
                )
                self.on_peer(peer)
        except OSError:
            pass
        finally:
            sock.close()

    def _broadcast_loop(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            while not self._stop.is_set():
                payload = json.dumps(
                    {
                        "magic": "MWB_HELLO",
                        "name": self.machine_name,
                        "platform": self.platform_name,
                        "tcp_port": self.tcp_port,
                        "udp_port": self.udp_port,
                        "key_tag": self._key_tag,
                    },
                    separators=(",", ":"),
                ).encode("utf-8")
                try:
                    sock.sendto(payload, ("255.255.255.255", DISCOVERY_PORT))
                except OSError:
                    pass
                self._stop.wait(2.0)
        finally:
            sock.close()
