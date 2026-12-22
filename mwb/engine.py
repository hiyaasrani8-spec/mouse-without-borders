"""Symmetric P2P engine for Mouse Without Borders (Windows <-> macOS)."""

from __future__ import annotations

import os
import queue
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from .config import AppConfig
from .input_base import BaseInputBackend, InputCallbacks
from .protocol import (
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
FILE_CHUNK_BYTES = 256 * 1024


def create_input_backend() -> BaseInputBackend:
    if sys.platform.startswith("win"):
        from .input_win import WindowsInputBackend

        return WindowsInputBackend()
    if sys.platform == "darwin":
        from .input_mac import MacInputBackend

        return MacInputBackend()
    raise RuntimeError(f"Unsupported OS: {sys.platform}")


@dataclass
class PeerSession:
    name: str
    ip: str
    tcp_port: int
    udp_port: int
    platform: str
    sock: socket.socket
    connected: bool = True
    latency_ms: Optional[float] = None
    last_ping_sent: float = 0.0
    udp_addr: Optional[Tuple[str, int]] = None
    udp_verified: bool = False
    send_queue: "queue.SimpleQueue[Tuple[dict, bytes]]" = field(default_factory=queue.SimpleQueue)
    lock: threading.Lock = field(default_factory=threading.Lock)


class MWBEngine:
    """Coordinates discovery, networking, input hooking/injection, clipboard, and files."""

    def __init__(
        self,
        config: AppConfig,
        backend: Optional[BaseInputBackend] = None,
        on_state_change: Optional[Callable[[], None]] = None,
        on_log: Optional[Callable[[str], None]] = None,
        on_file_received: Optional[Callable[[str, str], None]] = None,
        enable_discovery: bool = True,
    ) -> None:
        self.config = config
        self.backend = backend or create_input_backend()
        self.on_state_change = on_state_change or (lambda: None)
        self.on_log = on_log or (lambda msg: None)
        self.on_file_received = on_file_received or (lambda sender, path: None)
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

        # Clipboard tracking
        self._last_clip_seq = -1
        self._last_synced_clip = ""

        # Incoming file transfers keyed by transfer_id
        self._incoming_files: Dict[str, dict] = {}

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

    def update_security_key(self, new_key: str) -> None:
        new_key = new_key.strip()
        if not new_key:
            return
        self.config.security_key = new_key
        self._enc_key, self._mac_key = derive_keys(new_key)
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

        # Bind UDP socket for ultra-low-latency mouse movement
        self._udp_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._udp_sock.bind(("0.0.0.0", self.config.udp_port))
        self._udp_sock.settimeout(0.5)

        # Bind TCP server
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

        # Auto-connect any saved manual peers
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
        self.backend.stop_capture()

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

    def send_file_to_peer(self, peer_name: str, filepath: str) -> None:
        path = Path(filepath)
        if not path.is_file():
            self.log(f"File not found: {filepath}")
            return
        with self._peers_lock:
            peer = self._peers.get(peer_name)
        if not peer or not peer.connected:
            self.log(f"Peer '{peer_name}' is not connected.")
            return

        def sender() -> None:
            transfer_id = f"{int(time.time() * 1000)}-{os.getpid()}"
            size = path.stat().st_size
            filename = path.name
            self.log(f"Sending '{filename}' ({size / (1024 * 1024):.2f} MB) to {peer_name}...")
            peer.send_queue.put(
                ({"type": "file_start", "id": transfer_id, "name": filename, "size": size}, b"")
            )
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(FILE_CHUNK_BYTES)
                    if not chunk:
                        break
                    peer.send_queue.put(({"type": "file_chunk", "id": transfer_id}, chunk))
            peer.send_queue.put(({"type": "file_end", "id": transfer_id}, b""))
            self.log(f"Sent '{filename}' to {peer_name}.")

        threading.Thread(target=sender, name=f"MWB-FileSend-{peer_name}", daemon=True).start()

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

        # Deterministic tie-breaker so only one side initiates outbound TCP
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

            with self._peers_lock:
                old = self._peers.get(peer_name)
                if old and old.connected:
                    # Keep deterministic connection if both connected simultaneously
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
            try:
                msg, binary = peer.send_queue.get(timeout=0.5)
            except queue.Empty:
                continue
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
        peer.send_queue.put((None, b""))  # type: ignore[arg-type]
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

        with self._state_lock:
            if self._controlling_peer == peer.name:
                self._release_remote_control_locked()
            if self._controlled_by == peer.name:
                self._controlled_by = None

        self.log(f"Disconnected: {peer.name}")
        self.on_state_change()

    # ------------------------------------------------------------------
    # Neighbor Lookup & Edge Crossing
    # ------------------------------------------------------------------
    def _get_neighbor(self, direction: str) -> Optional[PeerSession]:
        """direction: 'left' or 'right' relative to self in machine_order."""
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
                    peer.send_queue.put(({"type": "layout", "order": self.config.machine_order}, b""))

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
                    peer.send_queue.put(
                        ({"type": "mouse_move", "dx": send_dx, "dy": send_dy}, b"")
                    )
            return True

        # Local mode: check if we hit an edge to cross into a neighbor machine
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
            peer.send_queue.put(({"type": "mouse_btn", "button": button, "down": is_down}, b""))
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
                peer.send_queue.put(
                    ({"type": "mouse_wheel", "wx": wheel_x, "wy": wheel_y}, b"")
                )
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
            peer.send_queue.put(({"type": "key", "key": canonical_key, "down": is_down}, b""))
        return True

    def _on_emergency_release(self) -> None:
        self._release_remote_control()
        self.log("Emergency release triggered (Ctrl+Alt+Home) -> returned to local PC.")

    def _enter_remote(self, peer: PeerSession, entry_edge: str, y_ratio: float) -> None:
        with self._state_lock:
            self._controlling_peer = peer.name
            self._controlled_by = None
            self._last_edge_switch_time = time.monotonic()
            self._frac_dx = 0.0
            self._frac_dy = 0.0
        self.backend.set_remote_capture(True)
        peer.send_queue.put(
            ({"type": "enter_screen", "edge": entry_edge, "y_ratio": y_ratio}, b"")
        )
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
                    peer.send_queue.put(({"type": "mouse_btn", "button": btn, "down": False}, b""))
                for key in list(self._pressed_remote_keys):
                    peer.send_queue.put(({"type": "key", "key": key, "down": False}, b""))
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

            # Record verified UDP NAT/endpoint address for matching peer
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

        # Determine which side the controller is on relative to us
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
            # Also allow crossing onward to a 3rd machine if any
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
            peer.send_queue.put(
                ({"type": "return_control", "edge": returning_edge, "y_ratio": y_ratio}, b"")
            )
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
            peer.send_queue.put(({"type": "pong", "ts": msg.get("ts")}, b""))

        elif mtype == "pong":
            ts = float(msg.get("ts", 0.0))
            if ts > 0:
                peer.latency_ms = round((time.monotonic() - ts) * 1000.0, 1)
                self.on_state_change()

        elif mtype == "file_start":
            tid = str(msg.get("id", ""))
            raw_name = os.path.basename(str(msg.get("name", "received_file"))) or "received_file"
            dl_dir = Path(self.config.download_dir)
            dl_dir.mkdir(parents=True, exist_ok=True)
            dest = self._unique_dest_path(dl_dir, raw_name)
            fh = dest.open("wb")
            self._incoming_files[tid] = {"fh": fh, "path": str(dest), "name": dest.name}

        elif mtype == "file_chunk":
            tid = str(msg.get("id", ""))
            entry = self._incoming_files.get(tid)
            if entry and binary:
                entry["fh"].write(binary)

        elif mtype == "file_end":
            tid = str(msg.get("id", ""))
            entry = self._incoming_files.pop(tid, None)
            if entry:
                entry["fh"].close()
                self.log(f"Received file '{entry['name']}' from {peer.name} -> {entry['path']}")
                self.on_file_received(peer.name, entry["path"])

    @staticmethod
    def _unique_dest_path(directory: Path, filename: str) -> Path:
        dest = directory / filename
        if not dest.exists():
            return dest
        stem = dest.stem
        suffix = dest.suffix
        counter = 1
        while True:
            candidate = directory / f"{stem}_{counter}{suffix}"
            if not candidate.exists():
                return candidate
            counter += 1

    # ------------------------------------------------------------------
    # Background Clipboard & Keepalive Loops
    # ------------------------------------------------------------------
    def _clipboard_loop(self) -> None:
        try:
            self._last_clip_seq = self.backend.get_clipboard_sequence()
        except Exception:
            self._last_clip_seq = -1

        while not self._stop_event.is_set():
            if self.config.share_clipboard:
                try:
                    seq = self.backend.get_clipboard_sequence()
                    if seq != self._last_clip_seq:
                        self._last_clip_seq = seq
                        text = self.backend.get_clipboard_text()
                        if (
                            text is not None
                            and len(text) <= 1_000_000
                            and text != self._last_synced_clip
                        ):
                            self._last_synced_clip = text
                            with self._peers_lock:
                                for peer in self._peers.values():
                                    if peer.connected:
                                        peer.send_queue.put(
                                            ({"type": "clipboard_text", "text": text}, b"")
                                        )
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
                        peer.send_queue.put(({"type": "ping", "ts": now}, b""))
                        self._send_udp_keepalive(peer)
            self._stop_event.wait(3.0)
