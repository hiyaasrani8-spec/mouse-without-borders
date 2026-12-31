"""Configuration persistence and default settings for Mouse Without Borders."""

from __future__ import annotations

import json
import os
import secrets
import socket
import string
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

from .protocol import DEFAULT_AUDIO_PORT, DEFAULT_TCP_PORT, DEFAULT_UDP_PORT


def generate_security_key() -> str:
    """Generate a readable 12-character PowerToys-style security key."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    parts = ["".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(3)]
    return "-".join(parts)


def default_config_path() -> Path:
    return Path.home() / ".mouse_without_borders" / "config.json"


def default_download_dir() -> Path:
    return Path.home() / "Downloads" / "MouseWithoutBorders"


@dataclass
class AppConfig:
    machine_name: str = field(default_factory=lambda: socket.gethostname())
    security_key: str = field(default_factory=generate_security_key)
    tcp_port: int = DEFAULT_TCP_PORT
    udp_port: int = DEFAULT_UDP_PORT
    audio_port: int = DEFAULT_AUDIO_PORT
    machine_order: List[str] = field(default_factory=list)
    manual_peers: Dict[str, Dict[str, object]] = field(default_factory=dict)
    mouse_speed: float = 1.5
    block_corners: bool = True
    wrap_edges: bool = False
    swap_ctrl_cmd: bool = True
    share_clipboard: bool = True
    share_files: bool = True
    audio_receive_enabled: bool = True
    audio_stream_enabled: bool = False
    audio_volume: float = 1.0
    audio_device: str = ""
    auto_start_service: bool = True
    download_dir: str = field(default_factory=lambda: str(default_download_dir()))
    _config_path: Optional[str] = field(default=None, repr=False, compare=False)

    @classmethod
    def load(cls, path: Path | None = None) -> "AppConfig":
        cfg_path = path or default_config_path()
        if cfg_path.exists():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                # Migrate legacy PowerToys-conflicting ports (15101/15102 -> 25101/25102)
                migrated = False
                if data.get("tcp_port") == 15101:
                    data["tcp_port"] = DEFAULT_TCP_PORT
                    migrated = True
                if data.get("udp_port") == 15102:
                    data["udp_port"] = DEFAULT_UDP_PORT
                    migrated = True
                if isinstance(data.get("manual_peers"), dict):
                    for info in data["manual_peers"].values():
                        if isinstance(info, dict):
                            if info.get("tcp_port") == 15101:
                                info["tcp_port"] = DEFAULT_TCP_PORT
                                migrated = True
                            if info.get("udp_port") == 15102:
                                info["udp_port"] = DEFAULT_UDP_PORT
                                migrated = True
                known = {
                    f.name
                    for f in cls.__dataclass_fields__.values()
                    if not f.name.startswith("_")
                }
                filtered = {k: v for k, v in data.items() if k in known}
                cfg = cls(**filtered)
                cfg._config_path = str(cfg_path)
                if cfg.machine_name not in cfg.machine_order:
                    cfg.machine_order.insert(0, cfg.machine_name)
                    migrated = True
                if migrated:
                    cfg.save(cfg_path)
                return cfg
            except Exception:
                pass
        cfg = cls(_config_path=str(cfg_path))
        cfg.machine_order = [cfg.machine_name]
        cfg.save(cfg_path)
        return cfg

    def save(self, path: Path | None = None) -> None:
        cfg_path = path or (Path(self._config_path) if self._config_path else default_config_path())
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        data = {k: v for k, v in asdict(self).items() if not k.startswith("_")}
        cfg_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
