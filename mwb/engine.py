"""Symmetric P2P engine for Mouse Without Borders (Windows <-> macOS)."""

from __future__ import annotations

import os
import queue
import shutil
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, List, Optional, Tuple

from .audio import AudioBridge
from .config import AppConfig
from .input_base import BaseInputBackend, InputCallbacks
from .protocol import (
    DEFAULT_AUDIO_PORT,
    DEFAULT_TCP_PORT,
    DEFAULT_UDP_PORT,
    UDP_MSG_KEEPALIVE,
    UDP_MSG_MOVE,
    UDP_MSG_WHEEL,
    DiscoveredPeer,
    LanDiscovery,
    decode_udp_move,
    derive_keys,
    encode_udp_move,
    get_local_ip,
    recv_tcp_frame,
    send_tcp_frame,
)

CORNER_GUARD_PX = 24
EDGE_ENTRY_MARGIN_PX = 14
EDGE_COOLDOWN_SEC = 0.14

# Streaming file transfer tuning:
# 256 KB chunks + 4 MB sliding window keeps RAM tiny (~4-6 MB even for 100 GB files)
# and lets mouse/keyboard control frames preempt between chunks with low latency.
FILE_CHUNK_BYTES = 256 * 1024
FILE_WINDOW_BYTES = 4 * 1024 * 1024
FILE_ACK_INTERVAL_BYTES = 512 * 1024
CLIPBOARD_CACHE_KEEP = 2


def create_input_backend() -> BaseInputBackend:
    if sys.platform.startswith("win"):
        from .input_win import WindowsInputBackend

        return WindowsInputBackend()
    if sys.platform == "darwin":
        from .input_mac import MacInputBackend

        return MacInputBackend()
    raise RuntimeError(f"Unsupported OS: {sys.platform}")


def _format_size(num_bytes: int) -> str:
    if num_bytes >= 1024**3:
        return f"{num_bytes / (1024**3):.2f} GB"
    if num_bytes >= 1024**2:
        return f"{num_bytes / (1024**2):.1f} MB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.0f} KB"
    return f"{num_bytes} B"


def _safe_rel_path(rel_posix: str) -> Optional[Path]:
    """Validate and convert a POSIX relative path to a safe local relative Path."""
    if not rel_posix or rel_posix.startswith("/") or rel_posix.startswith("\\"):
        return None
    if ":" in rel_posix:
        return None
    parts = [p for p in PurePosixPath(rel_posix.replace("\\", "/")).parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    return Path(*parts)


def _unique_name(directory: Path, name: str) -> str:
    """Return a unique entry name inside directory."""
    if not (directory / name).exists():
        return name
    p = Path(name)
    stem = p.stem
    suffix = p.suffix
    counter = 1
    while True:
        candidate = f"{stem}_{counter}{suffix}"
        if not (directory / candidate).exists():
            return candidate
        counter += 1


def _build_transfer_manifest(paths: List[str]) -> Tuple[List[str], List[dict], int, str]:
    """Expand files/folders recursively -> (roots, entries, total_size, display_name)."""
    roots: List[str] = []
    entries: List[dict] = []
    total_size = 0
    seen_roots: set[str] = set()

    for raw in paths:
        src = Path(raw)
        if not src.exists():
            continue
        base_name = src.name or "item"
        root_name = base_name
        idx = 1
        while root_name in seen_roots:
            p = Path(base_name)
            root_name = f"{p.stem}_{idx}{p.suffix}"
            idx += 1
        seen_roots.add(root_name)
        roots.append(root_name)

        if src.is_file():
            try:
                sz = src.stat().st_size
            except OSError:
                continue
            entries.append({"rel": root_name, "abs": str(src), "size": sz, "is_dir": False})
            total_size += sz
        elif src.is_dir():
            entries.append({"rel": root_name, "abs": str(src), "size": 0, "is_dir": True})
            for dirpath, dirnames, filenames in os.walk(src):
                rel_dir = Path(dirpath).relative_to(src)
                posix_dir = PurePosixPath(root_name, *rel_dir.parts) if rel_dir.parts else PurePosixPath(root_name)
                for dname in sorted(dirnames):
                    entries.append(
                        {"rel": str(posix_dir / dname), "abs": str(Path(dirpath) / dname), "size": 0, "is_dir": True}
                    )
                for fname in sorted(filenames):
                    fpath = Path(dirpath) / fname
                    try:
                        if not fpath.is_file():
                            continue
                        sz = fpath.stat().st_size
                    except OSError:
                        continue
                    entries.append(
                        {"rel": str(posix_dir / fname), "abs": str(fpath), "size": sz, "is_dir": False}
                    )
                    total_size += sz

    if not roots:
        display = ""
    elif len(roots) == 1:
        display = roots[0]
    else:
        display = f"{roots[0]} (+{len(roots) - 1} more)"
    return roots, entries, total_size, display


class PeerSession:
    """Peer TCP session with priority control queue + backpressured file chunk queue."""

    def __init__(
        self,
        name: str,
        ip: str,
        tcp_port: int,
        udp_port: int,
        platform: str,
        sock: socket.socket,
    ) -> None:
        self.name = name
        self.ip = ip
        self.tcp_port = tcp_port
        self.udp_port = udp_port
        self.audio_port = DEFAULT_AUDIO_PORT
        self.platform = platform
        self.sock = sock
        self.connected = True
        self.latency_ms: Optional[float] = None
        self.last_ping_sent: float = 0.0
        self.udp_addr: Optional[Tuple[str, int]] = None
        self.udp_verified: bool = False
        self.lock = threading.Lock()

        self._cond = threading.Condition()
        self._control_queue: "queue.SimpleQueue[Tuple[Optional[dict], bytes]]" = queue.SimpleQueue()
        self._file_queue: "queue.SimpleQueue[Tuple[dict, bytes]]" = queue.SimpleQueue()
        self._closed = False

    def put_control(self, msg: Optional[dict], binary: bytes = b"") -> None:
        with self._cond:
            self._control_queue.put((msg, binary))
            if msg is None:
                self._closed = True
            self._cond.notify()

    def put_file_chunk(self, msg: dict, binary: bytes) -> None:
        with self._cond:
            self._file_queue.put((msg, binary))
            self._cond.notify()

    def next_frame(self, timeout: float = 0.5) -> Optional[Tuple[Optional[dict], bytes]]:
        """Always dequeue control frames before file chunks so input never lags."""
        deadline = time.monotonic() + timeout
        with self._cond:
            while True:
                try:
                    return self._control_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    return self._file_queue.get_nowait()
                except queue.Empty:
                    pass
                if self._closed:
                    return (None, b"")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(timeout=remaining)

    def clear_file_queue(self) -> None:
        with self._cond:
            while True:
                try:
                    self._file_queue.get_nowait()
                except queue.Empty:
                    break


@dataclass
class OutgoingTransfer:
    tid: str
    peer_name: str
    display_name: str
    total_size: int
    is_clipboard: bool
    started_at: float = field(default_factory=time.monotonic)
    sent_bytes: int = 0
    acked_bytes: int = 0
    status: str = "sending"
    cancel_event: threading.Event = field(default_factory=threading.Event)
    ack_cond: threading.Condition = field(default_factory=threading.Condition)


@dataclass
class IncomingTransfer:
    tid: str
    peer_name: str
    display_name: str
    roots: List[str]
    total_size: int
    is_clipboard: bool
    base_dir: Path
    started_at: float = field(default_factory=time.monotonic)
    received_bytes: int = 0
    unacked_bytes: int = 0
    status: str = "receiving"
    current_fh: Optional[object] = None
    current_temp_path: Optional[Path] = None
    current_final_path: Optional[Path] = None
    current_expected_size: int = 0
    current_written: int = 0
    root_map: Dict[str, str] = field(default_factory=dict)


class MWBEngine:
    """Coordinates discovery, networking, input hooking/injection, clipboard, and files."""

    def __init__(
        self,
        config: AppConfig,
        backend: Optional[BaseInputBackend] = None,
        on_state_change: Optional[Callable[[], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
        on_file_received: Optional[Callable[[str, str], None]] = None,
        on_transfer_update: Optional[Callable[[List[dict]], None]] = None,
        enable_discovery: bool = True,
    ) -> None:
        self.config = config
        self.backend = backend or create_input_backend()
        self.on_state_change = on_state_change or (lambda: None)
        self.on_log = on_log or (lambda msg: None)
        self.on_file_received = on_file_received or (lambda sender, path: None)
        self.on_transfer_update = on_transfer_update or (lambda items: None)
        self.enable_discovery = enable_discovery

        self._enc_key, self._mac_key = derive_keys(self.config.security_key)
        self._running = False
        self._stop_event = threading.Event()

        self._peers_lock = threading.RLock()
        self._peers: Dict[str, PeerSession] = {}
        self._discovered: Dict[str, DiscoveredPeer] = {}
        self._connecting_ips: set[str] = set()

        # Control state
        self._state_lock = threading.Lock()
        self._controlling_peer: Optional[str] = None
        self._controlled_by: Optional[str] = None
        self._last_edge_switch_time: float = 0.0
        self._pressed_remote_keys: set[str] = set()
        self._pressed_remote_buttons: set[str] = set()

        # Sub-pixel fractional remainder for smooth Mouse Speed scaling
        self._frac_dx = 0.0
        self._frac_dy = 0.0

        # Network sockets & queues
        self._tcp_server: Optional[socket.socket] = None
        self._udp_sock: Optional[socket.socket] = None
        self._udp_send_queue: "queue.SimpleQueue[Tuple[str, int, bytes]]" = queue.SimpleQueue()
        self._udp_seq = 0
        self._discovery: Optional[LanDiscovery] = None
        self.audio = AudioBridge(
            audio_port=self.config.audio_port,
            enc_key=self._enc_key,
            mac_key=self._mac_key,
            receive_enabled=self.config.audio_receive_enabled,
            stream_enabled=self.config.audio_stream_enabled,
            volume=self.config.audio_volume,
            preferred_device=self.config.audio_device,
            on_log=self.log,
        )

        # Clipboard tracking (text + files with anti-echo)
        self._last_clip_seq = -1
        self._last_synced_clip = ""
        self._last_synced_files_sig: Tuple[str, ...] = ()

        # Streaming file transfer state
        self._transfers_lock = threading.Lock()
        self._outgoing: Dict[str, OutgoingTransfer] = {}
        self._incoming: Dict[str, IncomingTransfer] = {}
        self._recent_transfers: List[dict] = []
        self._last_progress_emit = 0.0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def active_remote_target(self) -> Optional[str]:
        return self._controlling_peer

    @property
    def controlled_by_peer(self) -> Optional[str]:
        return self._controlled_by

    def log(self, msg: str) -> None:
        self.on_log(msg)

    def get_peers_snapshot(self) -> List[dict]:
        with self._peers_lock:
            result = []
            for name in self.config.machine_order:
                if name == self.config.machine_name:
                    bounds = self.backend.get_screen_bounds()
                    result.append(
                        {
                            "name": name,
                            "is_self": True,
                            "platform": self.backend.platform_name,
                            "ip": get_local_ip(),
                            "connected": True,
                            "latency_ms": 0.0,
                            "screen": f"{bounds.width}x{bounds.height}",
                        }
                    )
                elif name in self._peers:
                    p = self._peers[name]
                    result.append(
                        {
                            "name": name,
                            "is_self": False,
                            "platform": p.platform,
                            "ip": p.ip,
                            "connected": p.connected,
                            "latency_ms": p.latency_ms,
                            "screen": "",
                        }
                    )
                elif name in self._discovered:
                    d = self._discovered[name]
                    result.append(
                        {
                            "name": name,
                            "is_self": False,
                            "platform": d.platform,
                            "ip": d.ip,
                            "connected": False,
                            "latency_ms": None,
                            "screen": "",
                        }
                    )
            return result

    def get_transfers_snapshot(self) -> List[dict]:
        now = time.monotonic()
        items: List[dict] = []
        with self._transfers_lock:
            for t in self._outgoing.values():
                elapsed = max(0.001, now - t.started_at)
                pct = 100.0 if t.total_size == 0 else min(100.0, (t.acked_bytes / t.total_size) * 100.0)
                items.append(
                    {
                        "id": t.tid,
                        "direction": "send",
                        "peer": t.peer_name,
                        "name": t.display_name,
                        "done": t.acked_bytes,
                        "total": t.total_size,
                        "pct": round(pct, 1),
                        "speed_mbps": round((t.sent_bytes / (1024 * 1024)) / elapsed, 1),
                        "status": t.status,
                        "is_clipboard": t.is_clipboard,
                    }
                )
            for t in self._incoming.values():
                elapsed = max(0.001, now - t.started_at)
                pct = 100.0 if t.total_size == 0 else min(100.0, (t.received_bytes / t.total_size) * 100.0)
                items.append(
                    {
                        "id": t.tid,
                        "direction": "recv",
                        "peer": t.peer_name,
                        "name": t.display_name,
                        "done": t.received_bytes,
                        "total": t.total_size,
                        "pct": round(pct, 1),
                        "speed_mbps": round((t.received_bytes / (1024 * 1024)) / elapsed, 1),
                        "status": t.status,
                        "is_clipboard": t.is_clipboard,
                    }
                )
            items.extend(self._recent_transfers[-4:])
        return items

    def _emit_transfer_update(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_progress_emit) < 0.2:
            return
        self._last_progress_emit = now
        self.on_transfer_update(self.get_transfers_snapshot())

    def _record_finished_transfer(self, info: dict) -> None:
        with self._transfers_lock:
            self._recent_transfers.append(info)
            if len(self._recent_transfers) > 8:
                self._recent_transfers = self._recent_transfers[-8:]
        self._emit_transfer_update(force=True)

    def cancel_transfer(self, tid: str) -> None:
        with self._transfers_lock:
            out = self._outgoing.get(tid)
            inc = self._incoming.get(tid)
        if out:
            out.status = "cancelling"
            out.cancel_event.set()
            with out.ack_cond:
                out.ack_cond.notify_all()
            with self._peers_lock:
                peer = self._peers.get(out.peer_name)
            if peer and peer.connected:
                peer.clear_file_queue()
                peer.put_control({"type": "file_cancel", "id": tid})
            self.log(f"Cancelled sending '{out.display_name}'.")
        if inc:
            self._abort_incoming(tid, "Cancelled by user")
            with self._peers_lock:
                peer = self._peers.get(inc.peer_name)
            if peer and peer.connected:
                peer.put_control({"type": "file_cancel", "id": tid})

    def update_security_key(self, new_key: str) -> None:
        new_key = new_key.strip()
        if not new_key:
            return
        self.config.security_key = new_key
        self._enc_key, self._mac_key = derive_keys(new_key)
        self.audio.update_keys(self._enc_key, self._mac_key)
        self.config.save()
        if self._discovery:
            self._discovery.update_security_key(new_key)
        self.disconnect_all()
        self.log("Security key updated. Reconnecting peers...")
        for info in list(self.config.manual_peers.values()):
            ip = str(info.get("ip", ""))
            port = int(info.get("tcp_port", DEFAULT_TCP_PORT))
            if ip:
                self.connect_to_ip(ip, port)
        self.on_state_change()

    def move_machine_in_order(self, machine_name: str, direction: int) -> None:
        """Move machine left (-1) or right (+1) in the screen layout order."""
        order = self.config.machine_order
        if machine_name not in order:
            return
        idx = order.index(machine_name)
        new_idx = idx + direction
        if 0 <= new_idx < len(order):
            order[idx], order[new_idx] = order[new_idx], order[idx]
            self.config.save()
            self._broadcast_layout()
            self.on_state_change()

    def remove_machine(self, machine_name: str) -> None:
        if machine_name == self.config.machine_name:
            return
        with self._peers_lock:
            peer = self._peers.pop(machine_name, None)
            if peer:
                self._close_peer_socket(peer)
            self._discovered.pop(machine_name, None)
            if machine_name in self.config.machine_order:
                self.config.machine_order.remove(machine_name)
            self.config.manual_peers.pop(machine_name, None)
            self.config.save()
        self.on_state_change()

    def start(self) -> None:
        if self._running:
            return
        ok, perm_msg = self.backend.check_permissions()
        if not ok:
            self.log(f"WARNING: {perm_msg}")
            self.backend.prompt_permissions()

        self._stop_event.clear()
        self._enc_key, self._mac_key = derive_keys(self.config.security_key)

        self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._udp_sock.bind(("0.0.0.0", self.config.udp_port))
        self._udp_sock.settimeout(0.5)

        self._tcp_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._tcp_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._tcp_server.bind(("0.0.0.0", self.config.tcp_port))
        self._tcp_server.listen(16)
        self._tcp_server.settimeout(0.5)

        self._running = True

        threading.Thread(target=self._tcp_accept_loop, name="MWB-TCP-Accept", daemon=True).start()
        threading.Thread(target=self._udp_recv_loop, name="MWB-UDP-Recv", daemon=True).start()
        threading.Thread(target=self._udp_send_loop, name="MWB-UDP-Send", daemon=True).start()
        threading.Thread(target=self._clipboard_loop, name="MWB-Clipboard", daemon=True).start()
        threading.Thread(target=self._keepalive_loop, name="MWB-Keepalive", daemon=True).start()

        if self.enable_discovery:
            self._discovery = LanDiscovery(
                machine_name=self.config.machine_name,
                platform_name=self.backend.platform_name,
                tcp_port=self.config.tcp_port,
                udp_port=self.config.udp_port,
                security_key=self.config.security_key,
                on_peer=self._on_peer_discovered,
            )
            self._discovery.start()

        callbacks = InputCallbacks(
            on_mouse_move=self._on_local_mouse_move,
            on_mouse_button=self._on_local_mouse_button,
            on_mouse_wheel=self._on_local_mouse_wheel,
            on_key_event=self._on_local_key_event,
            on_emergency_release=self._on_emergency_release,
        )
        self.backend.start_capture(callbacks)
        self.audio.update_keys(self._enc_key, self._mac_key)
        self.audio.start()

        for info in list(self.config.manual_peers.values()):
            ip = str(info.get("ip", ""))
            port = int(info.get("tcp_port", DEFAULT_TCP_PORT))
            if ip:
                self.connect_to_ip(ip, port)

        self.log(
            f"Service started on {get_local_ip()} (TCP:{self.config.tcp_port}, UDP:{self.config.udp_port})"
        )
        self.on_state_change()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._stop_event.set()
        self._release_remote_control()
        self.audio.stop()
        self.backend.stop_capture()

        # Wake and cancel any active outgoing/incoming transfers
        with self._transfers_lock:
            out_list = list(self._outgoing.values())
            inc_ids = list(self._incoming.keys())
        for out in out_list:
            out.cancel_event.set()
            with out.ack_cond:
                out.ack_cond.notify_all()
        for tid in inc_ids:
            self._abort_incoming(tid, "Service stopped")

        if self._discovery:
            self._discovery.stop()
            self._discovery = None
        if self._tcp_server:
            try:
                self._tcp_server.close()
            except OSError:
                pass
            self._tcp_server = None
        if self._udp_sock:
            try:
                self._udp_sock.close()
            except OSError:
                pass
            self._udp_sock = None

        self.disconnect_all()
        self.log("Service stopped.")
        self.on_state_change()

    def disconnect_all(self) -> None:
        self._release_remote_control()
        with self._peers_lock:
            for peer in list(self._peers.values()):
                self._close_peer_socket(peer)
            self._peers.clear()

    def connect_to_ip(self, ip: str, tcp_port: int = DEFAULT_TCP_PORT) -> None:
        ip = ip.strip()
        if not ip:
            return
        if ip in self._connecting_ips:
            return
        self._connecting_ips.add(ip)

        def worker() -> None:
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.settimeout(4.0)
                sock.connect((ip, tcp_port))
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.settimeout(None)
                self._handshake_and_run_peer(sock, ip, is_outbound=True)
            except Exception as exc:
                self.log(f"Connect to {ip}:{tcp_port} failed: {exc}")
            finally:
                self._connecting_ips.discard(ip)

        threading.Thread(target=worker, name=f"MWB-Connect-{ip}", daemon=True).start()

    # ------------------------------------------------------------------
    # Streaming File & Folder Transfer (Unlimited Size, Backpressured)
    # ------------------------------------------------------------------
    def send_file_to_peer(self, peer_name: str, filepath: str) -> None:
        self.send_paths_to_peer(peer_name, [filepath], is_clipboard=False)

    def send_paths_to_peer(
        self, peer_name: str, paths: List[str], is_clipboard: bool = False
    ) -> None:
        with self._peers_lock:
            peer = self._peers.get(peer_name)
        if not peer or not peer.connected:
            self.log(f"Peer '{peer_name}' is not connected.")
            return

        roots, entries, total_size, display_name = _build_transfer_manifest(paths)
        if not roots:
            return

        # If copying a new file to clipboard, cancel any older clipboard transfer to same peer
        if is_clipboard:
            with self._transfers_lock:
                stale_ids = [
                    t.tid
                    for t in self._outgoing.values()
                    if t.peer_name == peer_name and t.is_clipboard
                ]
            for sid in stale_ids:
                self.cancel_transfer(sid)

        tid = f"{int(time.time() * 1000)}-{os.getpid()}-{id(entries) & 0xFFFF:x}"
        out = OutgoingTransfer(
            tid=tid,
            peer_name=peer_name,
            display_name=display_name,
            total_size=total_size,
            is_clipboard=is_clipboard,
        )
        with self._transfers_lock:
            self._outgoing[tid] = out
        self._emit_transfer_update(force=True)

        def sender() -> None:
            action = "Copying" if is_clipboard else "Sending"
            self.log(
                f"{action} '{display_name}' ({_format_size(total_size)}) to {peer_name}..."
            )
            try:
                peer.put_file_chunk(
                    {
                        "type": "file_start",
                        "id": tid,
                        "roots": roots,
                        "name": display_name,
                        "total_size": total_size,
                        "is_clipboard": is_clipboard,
                    },
                    b"",
                )
                for entry in entries:
                    if out.cancel_event.is_set() or not peer.connected or self._stop_event.is_set():
                        break
                    if entry["is_dir"]:
                        peer.put_file_chunk(
                            {
                                "type": "file_entry",
                                "id": tid,
                                "rel": entry["rel"],
                                "size": 0,
                                "is_dir": True,
                            },
                            b"",
                        )
                        continue

                    peer.put_file_chunk(
                        {
                            "type": "file_entry",
                            "id": tid,
                            "rel": entry["rel"],
                            "size": entry["size"],
                            "is_dir": False,
                        },
                        b"",
                    )
                    with open(entry["abs"], "rb") as fh:
                        while not out.cancel_event.is_set() and peer.connected and not self._stop_event.is_set():
                            # Sliding-window backpressure keeps RAM bounded for multi-GB files
                            with out.ack_cond:
                                while (
                                    (out.sent_bytes - out.acked_bytes) >= FILE_WINDOW_BYTES
                                    and not out.cancel_event.is_set()
                                    and peer.connected
                                    and not self._stop_event.is_set()
                                ):
                                    out.ack_cond.wait(timeout=0.5)
                            if out.cancel_event.is_set() or not peer.connected or self._stop_event.is_set():
                                break
                            chunk = fh.read(FILE_CHUNK_BYTES)
                            if not chunk:
                                break
                            peer.put_file_chunk({"type": "file_chunk", "id": tid}, chunk)
                            out.sent_bytes += len(chunk)
                            self._emit_transfer_update()
                    if not out.cancel_event.is_set() and peer.connected:
                        peer.put_file_chunk({"type": "file_entry_done", "id": tid}, b"")

                if out.cancel_event.is_set() or not peer.connected or self._stop_event.is_set():
                    out.status = "cancelled"
                    peer.put_control({"type": "file_cancel", "id": tid})
                else:
                    peer.put_file_chunk({"type": "file_end", "id": tid}, b"")
                    # Wait briefly for final ack so progress bar reaches 100%
                    with out.ack_cond:
                        deadline = time.monotonic() + 5.0
                        while (
                            out.acked_bytes < out.total_size
                            and not out.cancel_event.is_set()
                            and peer.connected
                            and time.monotonic() < deadline
                        ):
                            out.ack_cond.wait(timeout=0.2)
                    if out.cancel_event.is_set():
                        out.status = "cancelled"
                    else:
                        out.acked_bytes = max(out.acked_bytes, out.total_size)
                        out.status = "done"
                        self.log(
                            f"{'Copied' if is_clipboard else 'Sent'} '{display_name}' ({_format_size(total_size)}) to {peer_name}."
                        )
            except Exception as exc:
                out.status = "error"
                self.log(f"Transfer error for '{display_name}': {exc}")
                if peer.connected:
                    peer.put_control({"type": "file_cancel", "id": tid})
            finally:
                elapsed = max(0.001, time.monotonic() - out.started_at)
                with self._transfers_lock:
                    self._outgoing.pop(tid, None)
                self._record_finished_transfer(
                    {
                        "id": tid,
                        "direction": "send",
                        "peer": peer_name,
                        "name": display_name,
                        "done": out.acked_bytes if out.status == "done" else out.sent_bytes,
                        "total": total_size,
                        "pct": 100.0 if out.status == "done" else round((out.acked_bytes / max(1, total_size)) * 100.0, 1),
                        "speed_mbps": round((out.sent_bytes / (1024 * 1024)) / elapsed, 1),
                        "status": out.status,
                        "is_clipboard": is_clipboard,
                    }
                )

        threading.Thread(target=sender, name=f"MWB-FileSend-{tid}", daemon=True).start()

    def _abort_incoming(self, tid: str, reason: str) -> None:
        with self._transfers_lock:
            inc = self._incoming.pop(tid, None)
        if not inc:
            return
        if inc.current_fh:
            try:
                inc.current_fh.close()  # type: ignore[union-attr]
            except Exception:
                pass
            inc.current_fh = None
        if inc.current_temp_path and inc.current_temp_path.exists():
            try:
                inc.current_temp_path.unlink()
            except OSError:
                pass
        if inc.is_clipboard and inc.base_dir.exists():
            try:
                shutil.rmtree(inc.base_dir, ignore_errors=True)
            except Exception:
                pass
        self.log(f"Incoming transfer '{inc.display_name}' aborted: {reason}")
        elapsed = max(0.001, time.monotonic() - inc.started_at)
        self._record_finished_transfer(
            {
                "id": tid,
                "direction": "recv",
                "peer": inc.peer_name,
                "name": inc.display_name,
                "done": inc.received_bytes,
                "total": inc.total_size,
                "pct": round((inc.received_bytes / max(1, inc.total_size)) * 100.0, 1),
                "speed_mbps": round((inc.received_bytes / (1024 * 1024)) / elapsed, 1),
                "status": "cancelled",
                "is_clipboard": inc.is_clipboard,
            }
        )

    def _prune_clipboard_cache(self, cache_root: Path) -> None:
        if not cache_root.exists():
            return
        try:
            dirs = sorted(
                (p for p in cache_root.iterdir() if p.is_dir()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            with self._transfers_lock:
                active_dirs = {str(inc.base_dir) for inc in self._incoming.values()}
            for old in dirs[CLIPBOARD_CACHE_KEEP:]:
                if str(old) not in active_dirs:
                    shutil.rmtree(old, ignore_errors=True)
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Discovery & Connection Handshake
    # ------------------------------------------------------------------
    def _on_peer_discovered(self, peer: DiscoveredPeer) -> None:
        with self._peers_lock:
            self._discovered[peer.name] = peer
            if peer.name not in self.config.machine_order:
                self.config.machine_order.append(peer.name)
                self.config.save()
            already = peer.name in self._peers and self._peers[peer.name].connected
        self.on_state_change()

        if not already and self.config.machine_name < peer.name:
            self.connect_to_ip(peer.ip, peer.tcp_port)

    def _tcp_accept_loop(self) -> None:
        while not self._stop_event.is_set() and self._tcp_server:
            try:
                client, addr = self._tcp_server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(
                target=self._handshake_and_run_peer,
                args=(client, addr[0], False),
                daemon=True,
            ).start()

    def _handshake_and_run_peer(
        self, sock: socket.socket, remote_ip: str, is_outbound: bool
    ) -> None:
        peer: Optional[PeerSession] = None
        try:
            hello = {
                "type": "hello",
                "name": self.config.machine_name,
                "platform": self.backend.platform_name,
                "udp_port": self.config.udp_port,
                "tcp_port": self.config.tcp_port,
                "audio_port": self.config.audio_port,
                "order": self.config.machine_order,
            }
            send_tcp_frame(sock, self._enc_key, self._mac_key, hello)
            resp = recv_tcp_frame(sock, self._enc_key, self._mac_key)
            if resp is None:
                sock.close()
                return
            msg, _ = resp
            if msg.get("type") != "hello":
                sock.close()
                return

            peer_name = str(msg.get("name", "")).strip()
            if not peer_name or peer_name == self.config.machine_name:
                sock.close()
                return

            peer = PeerSession(
                name=peer_name,
                ip=remote_ip,
                tcp_port=int(msg.get("tcp_port", DEFAULT_TCP_PORT)),
                udp_port=int(msg.get("udp_port", DEFAULT_UDP_PORT)),
                platform=str(msg.get("platform", "unknown")),
                sock=sock,
            )
            peer.audio_port = int(msg.get("audio_port", DEFAULT_AUDIO_PORT))

            with self._peers_lock:
                old = self._peers.get(peer_name)
                if old and old.connected:
                    if is_outbound and self.config.machine_name > peer_name:
                        sock.close()
                        return
                    self._close_peer_socket(old)
                self._peers[peer_name] = peer
                if peer_name not in self.config.machine_order:
                    self.config.machine_order.append(peer_name)
                self.config.manual_peers[peer_name] = {
                    "ip": remote_ip,
                    "tcp_port": peer.tcp_port,
                    "udp_port": peer.udp_port,
                }
                self.config.save()

            self.log(f"Connected: {peer_name} ({peer.platform} @ {remote_ip})")
            self._send_udp_keepalive(peer)
            self._sync_audio_target()
            self.on_state_change()

            writer = threading.Thread(
                target=self._peer_writer_loop, args=(peer,), name=f"MWB-Write-{peer_name}", daemon=True
            )
            writer.start()

            while not self._stop_event.is_set() and peer.connected:
                frame = recv_tcp_frame(sock, self._enc_key, self._mac_key)
                if frame is None:
                    break
                fmsg, fbin = frame
                self._handle_tcp_message(peer, fmsg, fbin)
        except Exception as exc:
            if not self._stop_event.is_set():
                self.log(f"Peer error ({remote_ip}): {exc}")
        finally:
            if peer is not None:
                self._on_peer_disconnected(peer)
            else:
                try:
                    sock.close()
                except OSError:
                    pass

    def _peer_writer_loop(self, peer: PeerSession) -> None:
        while not self._stop_event.is_set() and peer.connected:
            item = peer.next_frame(timeout=0.5)
            if item is None:
                continue
            msg, binary = item
            if msg is None:
                break
            try:
                with peer.lock:
                    send_tcp_frame(peer.sock, self._enc_key, self._mac_key, msg, binary)
            except OSError:
                peer.connected = False
                break

    def _close_peer_socket(self, peer: PeerSession) -> None:
        peer.connected = False
        peer.put_control(None, b"")
        try:
            peer.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            peer.sock.close()
        except OSError:
            pass

    def _on_peer_disconnected(self, peer: PeerSession) -> None:
        with self._peers_lock:
            current = self._peers.get(peer.name)
            if current is peer:
                self._peers.pop(peer.name, None)
        self._close_peer_socket(peer)

        # Release any blocked outgoing/incoming transfers for this peer
        with self._transfers_lock:
            out_list = [t for t in self._outgoing.values() if t.peer_name == peer.name]
            inc_ids = [t.tid for t in self._incoming.values() if t.peer_name == peer.name]
        for out in out_list:
            out.cancel_event.set()
            with out.ack_cond:
                out.ack_cond.notify_all()
        for tid in inc_ids:
            self._abort_incoming(tid, "Peer disconnected")

        with self._state_lock:
            if self._controlling_peer == peer.name:
                self._release_remote_control_locked()
            if self._controlled_by == peer.name:
                self._controlled_by = None

        self.log(f"Disconnected: {peer.name}")
        self._sync_audio_target()
        self.on_state_change()

    def _sync_audio_target(self) -> None:
        with self._peers_lock:
            target = None
            for p in self._peers.values():
                if p.connected:
                    target = (p.ip, p.audio_port)
                    break
        self.audio.set_target(target)

    def apply_audio_settings(
        self,
        receive_enabled: Optional[bool] = None,
        stream_enabled: Optional[bool] = None,
        volume: Optional[float] = None,
    ) -> None:
        if receive_enabled is not None:
            self.config.audio_receive_enabled = bool(receive_enabled)
            self.audio.set_receive_enabled(self.config.audio_receive_enabled)
        if stream_enabled is not None:
            self.config.audio_stream_enabled = bool(stream_enabled)
            self._sync_audio_target()
            self.audio.set_stream_enabled(self.config.audio_stream_enabled)
        if volume is not None:
            self.config.audio_volume = round(max(0.0, min(2.0, float(volume))), 2)
            self.audio.set_volume(self.config.audio_volume)
        self.config.save()

    # ------------------------------------------------------------------
    # Neighbor Lookup & Edge Crossing
    # ------------------------------------------------------------------
    def _get_neighbor(self, direction: str) -> Optional[PeerSession]:
        with self._peers_lock:
            order = [
                n
                for n in self.config.machine_order
                if n == self.config.machine_name or (n in self._peers and self._peers[n].connected)
            ]
            if self.config.machine_name not in order or len(order) < 2:
                return None
            idx = order.index(self.config.machine_name)
            if direction == "left":
                target_idx = idx - 1
                if target_idx < 0:
                    target_idx = len(order) - 1 if self.config.wrap_edges else -1
            else:
                target_idx = idx + 1
                if target_idx >= len(order):
                    target_idx = 0 if self.config.wrap_edges else -1
            if target_idx < 0 or target_idx == idx:
                return None
            return self._peers.get(order[target_idx])

    def _broadcast_layout(self) -> None:
        with self._peers_lock:
            for peer in self._peers.values():
                if peer.connected:
                    peer.put_control({"type": "layout", "order": self.config.machine_order})

    # ------------------------------------------------------------------
    # Local Input Hook Handlers (Sender Path)
    # ------------------------------------------------------------------
    def _on_local_mouse_move(self, x: int, y: int, dx: int, dy: int) -> bool:
        with self._state_lock:
            remote_name = self._controlling_peer

        if remote_name:
            with self._peers_lock:
                peer = self._peers.get(remote_name)
            if not peer or not peer.connected:
                self._release_remote_control()
                return False

            speed = max(0.2, min(5.0, float(self.config.mouse_speed)))
            fx = dx * speed + self._frac_dx
            fy = dy * speed + self._frac_dy
            send_dx = int(fx)
            send_dy = int(fy)
            self._frac_dx = fx - send_dx
            self._frac_dy = fy - send_dy

            if send_dx != 0 or send_dy != 0:
                if peer.udp_verified:
                    self._udp_seq = (self._udp_seq + 1) & 0xFFFFFFFF
                    pkt = encode_udp_move(
                        self._enc_key,
                        self._mac_key,
                        self._udp_seq,
                        send_dx,
                        send_dy,
                        msg_type=UDP_MSG_MOVE,
                    )
                    target_addr = peer.udp_addr or (peer.ip, peer.udp_port)
                    self._udp_send_queue.put((target_addr[0], target_addr[1], pkt))
                else:
                    peer.put_control({"type": "mouse_move", "dx": send_dx, "dy": send_dy})
            return True

        if time.monotonic() - self._last_edge_switch_time < EDGE_COOLDOWN_SEC:
            return False

        bounds = self.backend.get_screen_bounds()
        if self.config.block_corners:
            if y <= bounds.top + CORNER_GUARD_PX or y >= bounds.bottom - 1 - CORNER_GUARD_PX:
                return False

        y_ratio = max(0.0, min(1.0, (y - bounds.top) / max(1, bounds.height - 1)))

        if x >= bounds.right - 1 and dx >= 0:
            neighbor = self._get_neighbor("right")
            if neighbor:
                self._enter_remote(neighbor, entry_edge="left", y_ratio=y_ratio)
                return True
        elif x <= bounds.left and dx <= 0:
            neighbor = self._get_neighbor("left")
            if neighbor:
                self._enter_remote(neighbor, entry_edge="right", y_ratio=y_ratio)
                return True

        return False

    def _on_local_mouse_button(self, button: str, is_down: bool) -> bool:
        with self._state_lock:
            remote_name = self._controlling_peer
        if not remote_name:
            return False
        if is_down:
            self._pressed_remote_buttons.add(button)
        else:
            self._pressed_remote_buttons.discard(button)
        with self._peers_lock:
            peer = self._peers.get(remote_name)
        if peer and peer.connected:
            peer.put_control({"type": "mouse_btn", "button": button, "down": is_down})
        return True

    def _on_local_mouse_wheel(self, wheel_x: int, wheel_y: int) -> bool:
        with self._state_lock:
            remote_name = self._controlling_peer
        if not remote_name:
            return False
        with self._peers_lock:
            peer = self._peers.get(remote_name)
        if peer and peer.connected:
            if peer.udp_verified:
                self._udp_seq = (self._udp_seq + 1) & 0xFFFFFFFF
                pkt = encode_udp_move(
                    self._enc_key,
                    self._mac_key,
                    self._udp_seq,
                    0,
                    0,
                    wheel_x=wheel_x,
                    wheel_y=wheel_y,
                    msg_type=UDP_MSG_WHEEL,
                )
                target_addr = peer.udp_addr or (peer.ip, peer.udp_port)
                self._udp_send_queue.put((target_addr[0], target_addr[1], pkt))
            else:
                peer.put_control({"type": "mouse_wheel", "wx": wheel_x, "wy": wheel_y})
        return True

    def _on_local_key_event(self, canonical_key: str, is_down: bool, native_code: int) -> bool:
        with self._state_lock:
            remote_name = self._controlling_peer
        if not remote_name:
            return False
        if is_down:
            self._pressed_remote_keys.add(canonical_key)
        else:
            self._pressed_remote_keys.discard(canonical_key)
        with self._peers_lock:
            peer = self._peers.get(remote_name)
        if peer and peer.connected:
            peer.put_control({"type": "key", "key": canonical_key, "down": is_down})
        return True

    def _on_emergency_release(self) -> None:
        self._release_remote_control()
        self.log("Emergency release triggered (Ctrl+Alt+Esc/Home) -> returned to local PC.")

    def _enter_remote(self, peer: PeerSession, entry_edge: str, y_ratio: float) -> None:
        with self._state_lock:
            self._controlling_peer = peer.name
            self._controlled_by = None
            self._last_edge_switch_time = time.monotonic()
            self._frac_dx = 0.0
            self._frac_dy = 0.0
        self.backend.set_remote_capture(True)
        peer.put_control({"type": "enter_screen", "edge": entry_edge, "y_ratio": y_ratio})
        self.on_state_change()

    def _release_remote_control(self) -> None:
        with self._state_lock:
            self._release_remote_control_locked()
        self.on_state_change()

    def _release_remote_control_locked(self) -> None:
        remote_name = self._controlling_peer
        if remote_name:
            with self._peers_lock:
                peer = self._peers.get(remote_name)
            if peer and peer.connected:
                for btn in list(self._pressed_remote_buttons):
                    peer.put_control({"type": "mouse_btn", "button": btn, "down": False})
                for key in list(self._pressed_remote_keys):
                    peer.put_control({"type": "key", "key": key, "down": False})
        self._pressed_remote_buttons.clear()
        self._pressed_remote_keys.clear()
        self._controlling_peer = None
        self._last_edge_switch_time = time.monotonic()
        self.backend.set_remote_capture(False)

    # ------------------------------------------------------------------
    # Remote Input Receiver Path (UDP + TCP)
    # ------------------------------------------------------------------
    def _udp_send_loop(self) -> None:
        while not self._stop_event.is_set() and self._udp_sock:
            try:
                ip, port, pkt = self._udp_send_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._udp_sock.sendto(pkt, (ip, port))
            except OSError:
                pass

    def _udp_recv_loop(self) -> None:
        while not self._stop_event.is_set() and self._udp_sock:
            try:
                pkt, addr = self._udp_sock.recvfrom(512)
            except socket.timeout:
                continue
            except OSError:
                break
            decoded = decode_udp_move(self._enc_key, self._mac_key, pkt)
            if decoded is None:
                continue
            msg_type, _seq, dx, dy, wheel_x, wheel_y, _flags = decoded

            with self._peers_lock:
                for p in self._peers.values():
                    if p.connected and (p.ip == addr[0] or len(self._peers) == 1):
                        p.udp_addr = addr
                        p.udp_verified = True

            if msg_type == UDP_MSG_KEEPALIVE:
                continue

            with self._state_lock:
                controller = self._controlled_by
            if not controller:
                continue

            if msg_type == UDP_MSG_WHEEL:
                self.backend.inject_mouse_wheel(wheel_x, wheel_y)
                continue

            if msg_type == UDP_MSG_MOVE:
                cx, cy = self.backend.move_cursor_delta(dx, dy)
                self._check_return_edge(controller, cx, cy, dx)

    def _check_return_edge(self, controller_name: str, cx: int, cy: int, dx: int) -> None:
        if time.monotonic() - self._last_edge_switch_time < EDGE_COOLDOWN_SEC:
            return
        bounds = self.backend.get_screen_bounds()
        if self.config.block_corners:
            if cy <= bounds.top + CORNER_GUARD_PX or cy >= bounds.bottom - 1 - CORNER_GUARD_PX:
                return

        y_ratio = max(0.0, min(1.0, (cy - bounds.top) / max(1, bounds.height - 1)))

        with self._peers_lock:
            peer = self._peers.get(controller_name)
        if not peer or not peer.connected:
            return

        order = self.config.machine_order
        if controller_name in order and self.config.machine_name in order:
            ctrl_idx = order.index(controller_name)
            self_idx = order.index(self.config.machine_name)
        else:
            ctrl_idx, self_idx = 0, 1

        returning_edge = None
        if ctrl_idx < self_idx and cx <= bounds.left and dx < 0:
            returning_edge = "right"
        elif ctrl_idx > self_idx and cx >= bounds.right - 1 and dx > 0:
            returning_edge = "left"
        else:
            if cx >= bounds.right - 1 and dx > 0:
                next_peer = self._get_neighbor("right")
                if next_peer and next_peer.name == controller_name and self.config.wrap_edges:
                    returning_edge = "left"
            elif cx <= bounds.left and dx < 0:
                prev_peer = self._get_neighbor("left")
                if prev_peer and prev_peer.name == controller_name and self.config.wrap_edges:
                    returning_edge = "right"

        if returning_edge:
            with self._state_lock:
                self._controlled_by = None
                self._last_edge_switch_time = time.monotonic()
            peer.put_control({"type": "return_control", "edge": returning_edge, "y_ratio": y_ratio})
            self.on_state_change()

    def _handle_tcp_message(self, peer: PeerSession, msg: dict, binary: bytes) -> None:
        mtype = msg.get("type")

        if mtype == "enter_screen":
            edge = msg.get("edge", "left")
            y_ratio = float(msg.get("y_ratio", 0.5))
            bounds = self.backend.get_screen_bounds()
            ty = int(bounds.top + max(0.0, min(1.0, y_ratio)) * (bounds.height - 1))
            tx = (
                bounds.left + EDGE_ENTRY_MARGIN_PX
                if edge == "left"
                else bounds.right - 1 - EDGE_ENTRY_MARGIN_PX
            )
            with self._state_lock:
                self._controlling_peer = None
                self._controlled_by = peer.name
                self._last_edge_switch_time = time.monotonic()
            self.backend.set_remote_capture(False)
            self.backend.set_cursor_pos(tx, ty)
            self.on_state_change()

        elif mtype == "return_control":
            edge = msg.get("edge", "right")
            y_ratio = float(msg.get("y_ratio", 0.5))
            bounds = self.backend.get_screen_bounds()
            ty = int(bounds.top + max(0.0, min(1.0, y_ratio)) * (bounds.height - 1))
            tx = (
                bounds.right - 1 - EDGE_ENTRY_MARGIN_PX
                if edge == "right"
                else bounds.left + EDGE_ENTRY_MARGIN_PX
            )
            with self._state_lock:
                self._release_remote_control_locked()
            self.backend.set_cursor_pos(tx, ty)
            self.on_state_change()

        elif mtype == "mouse_move":
            with self._state_lock:
                controller = self._controlled_by
            if controller:
                dx = int(msg.get("dx", 0))
                dy = int(msg.get("dy", 0))
                cx, cy = self.backend.move_cursor_delta(dx, dy)
                self._check_return_edge(controller, cx, cy, dx)

        elif mtype == "mouse_wheel":
            with self._state_lock:
                controller = self._controlled_by
            if controller:
                self.backend.inject_mouse_wheel(int(msg.get("wx", 0)), int(msg.get("wy", 0)))

        elif mtype == "mouse_btn":
            self.backend.inject_mouse_button(str(msg.get("button", "left")), bool(msg.get("down")))

        elif mtype == "key":
            self.backend.inject_key(
                str(msg.get("key", "")),
                bool(msg.get("down")),
                swap_ctrl_cmd=self.config.swap_ctrl_cmd,
            )

        elif mtype == "clipboard_text":
            if self.config.share_clipboard:
                text = str(msg.get("text", ""))
                self._last_synced_clip = text
                self.backend.set_clipboard_text(text)
                self._last_clip_seq = self.backend.get_clipboard_sequence()

        elif mtype == "layout":
            new_order = [str(x) for x in msg.get("order", []) if str(x)]
            if self.config.machine_name in new_order:
                self.config.machine_order = new_order
                self.config.save()
                self.on_state_change()

        elif mtype == "ping":
            peer.put_control({"type": "pong", "ts": msg.get("ts")})

        elif mtype == "pong":
            ts = float(msg.get("ts", 0.0))
            if ts > 0:
                peer.latency_ms = round((time.monotonic() - ts) * 1000.0, 1)
                self.on_state_change()

        elif mtype == "file_ack":
            tid = str(msg.get("id", ""))
            acked = int(msg.get("bytes", 0))
            with self._transfers_lock:
                out = self._outgoing.get(tid)
            if out:
                with out.ack_cond:
                    if acked > out.acked_bytes:
                        out.acked_bytes = acked
                    out.ack_cond.notify_all()
                self._emit_transfer_update()

        elif mtype == "file_cancel":
            tid = str(msg.get("id", ""))
            with self._transfers_lock:
                out = self._outgoing.get(tid)
            if out:
                out.cancel_event.set()
                with out.ack_cond:
                    out.ack_cond.notify_all()
            self._abort_incoming(tid, "Cancelled by peer")

        elif mtype == "file_start":
            tid = str(msg.get("id", ""))
            is_clipboard = bool(msg.get("is_clipboard", False))
            if is_clipboard and not self.config.share_files:
                peer.put_control({"type": "file_cancel", "id": tid})
                return
            total_size = int(msg.get("total_size", msg.get("size", 0)))
            display_name = str(msg.get("name", "received_file"))
            raw_roots = [str(r) for r in msg.get("roots", []) if str(r)]
            if not raw_roots:
                raw_roots = [os.path.basename(display_name) or "received_file"]

            dl_dir = Path(self.config.download_dir)
            dl_dir.mkdir(parents=True, exist_ok=True)

            # Check free disk space before accepting huge files
            try:
                free_bytes = shutil.disk_usage(dl_dir).free
                if total_size > 0 and free_bytes < total_size + 10 * 1024 * 1024:
                    self.log(
                        f"Not enough disk space for '{display_name}' ({_format_size(total_size)} needed, {_format_size(free_bytes)} free)."
                    )
                    peer.put_control({"type": "file_cancel", "id": tid})
                    return
            except OSError:
                pass

            if is_clipboard:
                cache_root = dl_dir / ".clipboard_cache"
                base_dir = cache_root / tid
                base_dir.mkdir(parents=True, exist_ok=True)
                self._prune_clipboard_cache(cache_root)
            else:
                base_dir = dl_dir

            root_map: Dict[str, str] = {}
            for r in raw_roots:
                safe_r = os.path.basename(r.replace("\\", "/")) or "item"
                root_map[r] = safe_r if is_clipboard else _unique_name(base_dir, safe_r)

            inc = IncomingTransfer(
                tid=tid,
                peer_name=peer.name,
                display_name=display_name,
                roots=raw_roots,
                total_size=total_size,
                is_clipboard=is_clipboard,
                base_dir=base_dir,
                root_map=root_map,
            )
            with self._transfers_lock:
                self._incoming[tid] = inc
            self.log(
                f"{'Receiving copied' if is_clipboard else 'Receiving'} '{display_name}' ({_format_size(total_size)}) from {peer.name}..."
            )
            self._emit_transfer_update(force=True)

        elif mtype == "file_entry":
            tid = str(msg.get("id", ""))
            with self._transfers_lock:
                inc = self._incoming.get(tid)
            if not inc:
                return
            rel_path = _safe_rel_path(str(msg.get("rel", "")))
            if rel_path is None:
                self._abort_incoming(tid, "Invalid path in transfer")
                peer.put_control({"type": "file_cancel", "id": tid})
                return
            parts = list(rel_path.parts)
            mapped_root = inc.root_map.get(parts[0], parts[0])
            dest = inc.base_dir / Path(mapped_root, *parts[1:])

            if bool(msg.get("is_dir", False)):
                dest.mkdir(parents=True, exist_ok=True)
                return

            if inc.current_fh:
                try:
                    inc.current_fh.close()  # type: ignore[union-attr]
                except Exception:
                    pass
                inc.current_fh = None

            dest.parent.mkdir(parents=True, exist_ok=True)
            temp_path = dest.with_name(dest.name + ".mwbpart")
            inc.current_temp_path = temp_path
            inc.current_final_path = dest
            inc.current_expected_size = int(msg.get("size", 0))
            inc.current_written = 0
            inc.current_fh = temp_path.open("wb")

        elif mtype == "file_chunk":
            tid = str(msg.get("id", ""))
            with self._transfers_lock:
                inc = self._incoming.get(tid)
            if not inc or not inc.current_fh or not binary:
                return
            try:
                inc.current_fh.write(binary)  # type: ignore[union-attr]
            except OSError as exc:
                self._abort_incoming(tid, f"Disk write failed: {exc}")
                peer.put_control({"type": "file_cancel", "id": tid})
                return
            n = len(binary)
            inc.current_written += n
            inc.received_bytes += n
            inc.unacked_bytes += n
            if inc.unacked_bytes >= FILE_ACK_INTERVAL_BYTES:
                inc.unacked_bytes = 0
                peer.put_control({"type": "file_ack", "id": tid, "bytes": inc.received_bytes})
            self._emit_transfer_update()

        elif mtype == "file_entry_done":
            tid = str(msg.get("id", ""))
            with self._transfers_lock:
                inc = self._incoming.get(tid)
            if not inc:
                return
            if inc.current_fh:
                try:
                    inc.current_fh.close()  # type: ignore[union-attr]
                except Exception:
                    pass
                inc.current_fh = None
            if inc.current_temp_path and inc.current_final_path:
                if inc.current_expected_size > 0 and inc.current_written != inc.current_expected_size:
                    self._abort_incoming(tid, "File size mismatch")
                    peer.put_control({"type": "file_cancel", "id": tid})
                    return
                os.replace(inc.current_temp_path, inc.current_final_path)
            inc.current_temp_path = None
            inc.current_final_path = None
            if inc.unacked_bytes > 0:
                inc.unacked_bytes = 0
                peer.put_control({"type": "file_ack", "id": tid, "bytes": inc.received_bytes})

        elif mtype == "file_end":
            tid = str(msg.get("id", ""))
            with self._transfers_lock:
                inc = self._incoming.pop(tid, None)
            if not inc:
                return
            if inc.current_fh:
                try:
                    inc.current_fh.close()  # type: ignore[union-attr]
                except Exception:
                    pass
                inc.current_fh = None
                if inc.current_temp_path and inc.current_final_path:
                    os.replace(inc.current_temp_path, inc.current_final_path)

            peer.put_control({"type": "file_ack", "id": tid, "bytes": inc.received_bytes})

            final_roots = [
                str(inc.base_dir / inc.root_map.get(r, r))
                for r in inc.roots
                if (inc.base_dir / inc.root_map.get(r, r)).exists()
            ]

            if inc.is_clipboard and final_roots:
                self._last_synced_files_sig = tuple(sorted(final_roots))
                ok = self.backend.set_clipboard_files(final_roots)
                try:
                    self._last_clip_seq = self.backend.get_clipboard_sequence()
                except Exception:
                    pass
                if ok:
                    self.log(
                        f"READY TO PASTE (Ctrl+V / Cmd+V): '{inc.display_name}' ({_format_size(inc.received_bytes)}) from {peer.name}!"
                    )
                else:
                    self.log(
                        f"Received '{inc.display_name}' -> {final_roots[0]} (clipboard unavailable)."
                    )
            elif final_roots:
                self.log(
                    f"Received '{inc.display_name}' ({_format_size(inc.received_bytes)}) from {peer.name} -> {final_roots[0]}"
                )
                self.on_file_received(peer.name, final_roots[0])

            elapsed = max(0.001, time.monotonic() - inc.started_at)
            self._record_finished_transfer(
                {
                    "id": tid,
                    "direction": "recv",
                    "peer": inc.peer_name,
                    "name": inc.display_name,
                    "done": inc.received_bytes,
                    "total": inc.total_size,
                    "pct": 100.0,
                    "speed_mbps": round((inc.received_bytes / (1024 * 1024)) / elapsed, 1),
                    "status": "ready_paste" if inc.is_clipboard else "done",
                    "is_clipboard": inc.is_clipboard,
                }
            )

    # ------------------------------------------------------------------
    # Background Clipboard (Text + Files) & Keepalive Loops
    # ------------------------------------------------------------------
    def _clipboard_loop(self) -> None:
        try:
            self._last_clip_seq = self.backend.get_clipboard_sequence()
            init_files = self.backend.get_clipboard_files()
            if init_files:
                self._last_synced_files_sig = tuple(sorted(init_files))
        except Exception:
            self._last_clip_seq = -1

        while not self._stop_event.is_set():
            try:
                seq = self.backend.get_clipboard_sequence()
                if seq != self._last_clip_seq:
                    self._last_clip_seq = seq
                    handled_files = False

                    if self.config.share_files:
                        files = [f for f in self.backend.get_clipboard_files() if os.path.exists(f)]
                        if files:
                            handled_files = True
                            sig = tuple(sorted(files))
                            if sig != self._last_synced_files_sig:
                                self._last_synced_files_sig = sig
                                with self._peers_lock:
                                    peer_names = [
                                        p.name for p in self._peers.values() if p.connected
                                    ]
                                for pname in peer_names:
                                    self.send_paths_to_peer(pname, files, is_clipboard=True)

                    if not handled_files and self.config.share_clipboard:
                        text = self.backend.get_clipboard_text()
                        if (
                            text is not None
                            and len(text) <= 1_000_000
                            and text != self._last_synced_clip
                        ):
                            self._last_synced_clip = text
                            self._last_synced_files_sig = ()
                            with self._peers_lock:
                                for peer in self._peers.values():
                                    if peer.connected:
                                        peer.put_control({"type": "clipboard_text", "text": text})
            except Exception:
                pass
            self._stop_event.wait(0.35)

    def _send_udp_keepalive(self, peer: PeerSession) -> None:
        self._udp_seq = (self._udp_seq + 1) & 0xFFFFFFFF
        pkt = encode_udp_move(
            self._enc_key,
            self._mac_key,
            self._udp_seq,
            0,
            0,
            msg_type=UDP_MSG_KEEPALIVE,
        )
        target = peer.udp_addr or (peer.ip, peer.udp_port)
        self._udp_send_queue.put((target[0], target[1], pkt))

    def _keepalive_loop(self) -> None:
        while not self._stop_event.is_set():
            now = time.monotonic()
            with self._peers_lock:
                for peer in list(self._peers.values()):
                    if peer.connected:
                        peer.put_control({"type": "ping", "ts": now})
                        self._send_udp_keepalive(peer)
            self._stop_event.wait(3.0)
