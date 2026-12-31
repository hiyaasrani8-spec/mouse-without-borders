"""Zero-dependency browser-based PowerToys UI fallback (for macOS without tkinter or --web)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import List
from urllib.parse import urlparse

from .config import AppConfig, generate_security_key
from .engine import MWBEngine
from .protocol import DEFAULT_TCP_PORT, get_local_ip

WEB_PORT = 15105

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Mouse Without Borders — Windows ↔ Mac</title>
<style>
  :root {
    --bg: #171717; --card: #242424; --alt: #2e2e2e; --border: #3a3a3a;
    --blue: #0078d4; --cyan: #4cc2ff; --green: #57c968; --warn: #f2b84b;
    --text: #f3f3f3; --muted: #a8a8a8;
  }
  * { box-sizing: border-box; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; }
  body { margin: 0; background: var(--bg); color: var(--text); padding: 20px; }
  .wrap { max-width: 920px; margin: 0 auto; }
  .header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px; gap: 12px; flex-wrap: wrap; }
  h1 { margin: 0; font-size: 22px; }
  .sub { color: var(--muted); font-size: 13px; margin-top: 4px; }
  .badge { padding: 6px 12px; border-radius: 6px; font-weight: 600; font-size: 13px; background: #263b2a; color: var(--green); }
  .card { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; margin-bottom: 12px; }
  .card h2 { margin: 0 0 10px 0; font-size: 15px; }
  .row { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 8px; }
  input[type=text], input[type=number] {
    background: var(--alt); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 7px 10px; font-size: 13px; outline: none;
  }
  input[type=text]:focus { border-color: var(--cyan); }
  button {
    background: #353535; color: var(--text); border: 0; border-radius: 6px;
    padding: 7px 12px; font-size: 13px; cursor: pointer;
  }
  button.primary { background: var(--blue); font-weight: 600; }
  button.danger { background: #662929; }
  button:hover { filter: brightness(1.12); }
  .peers { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .peer {
    background: var(--alt); border: 1px solid var(--border); border-radius: 8px;
    padding: 12px; min-width: 210px;
  }
  .peer.active { border: 2px solid var(--cyan); }
  .peer.connected { border-color: var(--green); }
  .peer .os { font-size: 11px; font-weight: 700; color: var(--cyan); }
  .peer .name { font-size: 16px; font-weight: 700; margin: 2px 0; }
  .peer .meta { font-size: 12px; color: var(--green); margin-bottom: 8px; }
  .peer .meta.off { color: var(--warn); }
  .arrow { font-size: 18px; color: var(--muted); }
  .log {
    background: #121212; border-radius: 6px; padding: 10px; height: 140px;
    overflow-y: auto; font-family: ui-monospace, Menlo, Consolas, monospace; font-size: 12px; color: #cfcfcf;
  }
  label.chk { display: inline-flex; align-items: center; gap: 6px; margin-right: 14px; font-size: 13px; cursor: pointer; }
</style>
</head>
<body>
<div class="wrap">
  <div class="header">
    <div>
      <h1>Mouse Without Borders</h1>
      <div class="sub">Your IP: <strong id="myIp">...</strong> &nbsp;•&nbsp; Emergency return: <code>Ctrl + Alt + Home</code></div>
    </div>
    <div style="display:flex;gap:8px;align-items:center;">
      <span id="statusBadge" class="badge">Starting...</span>
      <button id="btnToggle" class="primary" onclick="toggleService()">Stop Service</button>
    </div>
  </div>

  <div class="card">
    <h2>1. Security Key & Quick Connect</h2>
    <div class="row">
      <span style="color:var(--muted);font-size:13px;">Security Key:</span>
      <input id="secKey" type="text" style="width:190px;color:var(--cyan);font-weight:700;" />
      <button onclick="genKey()">New Key</button>
      <button class="primary" onclick="applyKey()">Apply Key</button>
      <span style="color:var(--muted);font-size:13px;margin-left:10px;">Name:</span>
      <input id="machName" type="text" style="width:160px;" />
      <button onclick="saveName()">Save</button>
    </div>
    <div class="row" style="margin-bottom:0;">
      <span style="color:var(--muted);font-size:13px;">Connect by IP:</span>
      <input id="peerIp" type="text" placeholder="e.g. 192.168.1.10" style="width:190px;" />
      <button class="primary" onclick="connectIp()">Connect</button>
    </div>
  </div>

  <div class="card">
    <h2>2. Device Layout (Arrange Left ⇄ Right to match your desk)</h2>
    <div id="peers" class="peers"></div>
  </div>

  <div class="card">
    <h2>3. Mouse Speed & Cross-Platform Options</h2>
    <div class="row">
      <span style="font-size:13px;">Remote Mouse Speed:</span>
      <input id="speedSlider" type="range" min="0.5" max="4.0" step="0.1" oninput="updateSpeed(this.value)" style="width:220px;" />
      <strong id="speedVal" style="color:var(--cyan);">1.5x</strong>
    </div>
    <div class="row" style="margin-bottom:0;">
      <label class="chk"><input id="chkSwap" type="checkbox" onchange="saveToggles()" /> Swap Ctrl ↔ Cmd</label>
      <label class="chk"><input id="chkClip" type="checkbox" onchange="saveToggles()" /> Share Text Clipboard</label>
      <label class="chk"><input id="chkFiles" type="checkbox" onchange="saveToggles()" /> Copy-Paste Files (Any Size)</label>
      <label class="chk"><input id="chkCorner" type="checkbox" onchange="saveToggles()" /> Block Screen Corners</label>
      <label class="chk"><input id="chkWrap" type="checkbox" onchange="saveToggles()" /> Wrap Edges</label>
    </div>
    <div class="row" style="margin-top:8px;margin-bottom:0;">
      <label class="chk"><input id="chkAudioRecv" type="checkbox" onchange="saveAudio()" /> Hear Mac Audio (Headphones)</label>
      <label class="chk"><input id="chkAudioStream" type="checkbox" onchange="saveAudio()" /> Stream Mac Audio → PC</label>
      <span style="font-size:13px;">Vol:</span>
      <input id="audioVol" type="range" min="0" max="200" step="5" oninput="updateAudioVol(this.value)" style="width:120px;" />
      <strong id="audioVolVal" style="color:var(--cyan);font-size:12px;">100%</strong>
      <span id="audioStatus" style="margin-left:auto;font-size:12px;color:var(--muted);">Audio: Idle</span>
    </div>
  </div>

  <div class="card">
    <h2>4. Activity Log & File Sharing</h2>
    <div class="row">
      <span id="dlDir" style="color:var(--muted);font-size:12px;flex:1;"></span>
      <input id="fileInput" type="file" style="display:none;" onchange="uploadSelectedFile()" />
    </div>
    <div id="transfersBox" style="margin-bottom:8px;"></div>
    <div id="logBox" class="log"></div>
  </div>
</div>

<script>
let targetPeerForFile = "";
let editingInputs = false;

async function post(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {})
  });
  return res.json();
}

function toggleService() { post("/api/toggle").then(refresh); }
function genKey() {
  post("/api/gen_key").then(d => { document.getElementById("secKey").value = d.key; });
}
function applyKey() {
  post("/api/apply_key", { key: document.getElementById("secKey").value }).then(refresh);
}
function saveName() {
  post("/api/save_name", { name: document.getElementById("machName").value }).then(refresh);
}
function connectIp() {
  post("/api/connect", { ip: document.getElementById("peerIp").value }).then(refresh);
}
function movePeer(name, dir) {
  post("/api/move", { name, dir }).then(refresh);
}
function removePeer(name) {
  post("/api/remove", { name }).then(refresh);
}
function updateSpeed(v) {
  document.getElementById("speedVal").textContent = parseFloat(v).toFixed(1) + "x";
  post("/api/settings", { mouse_speed: parseFloat(v) });
}
function saveToggles() {
  post("/api/settings", {
    swap_ctrl_cmd: document.getElementById("chkSwap").checked,
    share_clipboard: document.getElementById("chkClip").checked,
    share_files: document.getElementById("chkFiles").checked,
    block_corners: document.getElementById("chkCorner").checked,
    wrap_edges: document.getElementById("chkWrap").checked,
  });
}
function cancelTransfer(id) {
  post("/api/cancel_transfer", { id }).then(refresh);
}
function saveAudio() {
  post("/api/audio", {
    receive_enabled: document.getElementById("chkAudioRecv").checked,
    stream_enabled: document.getElementById("chkAudioStream").checked,
  });
}
function updateAudioVol(v) {
  document.getElementById("audioVolVal").textContent = v + "%";
  post("/api/audio", { volume: parseFloat(v) / 100.0 });
}
function pickFile(peerName) {
  targetPeerForFile = peerName;
  document.getElementById("fileInput").click();
}
async function uploadSelectedFile() {
  const inp = document.getElementById("fileInput");
  if (!inp.files.length || !targetPeerForFile) return;
  const f = inp.files[0];
  const buf = await f.arrayBuffer();
  await fetch("/api/send_file?peer=" + encodeURIComponent(targetPeerForFile) + "&name=" + encodeURIComponent(f.name), {
    method: "POST",
    body: buf
  });
  inp.value = "";
  refresh();
}

async function refresh() {
  try {
    const res = await fetch("/api/state");
    const s = await res.json();
    document.getElementById("myIp").textContent = s.ip;
    document.getElementById("dlDir").textContent = "Downloads: " + s.config.download_dir;
    document.getElementById("btnToggle").textContent = s.running ? "Stop Service" : "Start Service";
    document.getElementById("statusBadge").textContent = s.banner;

    const activeEl = document.activeElement;
    if (activeEl !== document.getElementById("secKey")) {
      document.getElementById("secKey").value = s.config.security_key;
    }
    if (activeEl !== document.getElementById("machName")) {
      document.getElementById("machName").value = s.config.machine_name;
    }
    document.getElementById("speedSlider").value = s.config.mouse_speed;
    document.getElementById("speedVal").textContent = parseFloat(s.config.mouse_speed).toFixed(1) + "x";
    document.getElementById("chkSwap").checked = s.config.swap_ctrl_cmd;
    document.getElementById("chkClip").checked = s.config.share_clipboard;
    document.getElementById("chkFiles").checked = s.config.share_files;
    document.getElementById("chkCorner").checked = s.config.block_corners;
    document.getElementById("chkWrap").checked = s.config.wrap_edges;
    if (s.audio) {
      document.getElementById("chkAudioRecv").checked = s.audio.receive_enabled;
      document.getElementById("chkAudioStream").checked = s.audio.stream_enabled;
      document.getElementById("audioVol").value = Math.round(s.audio.volume * 100);
      document.getElementById("audioVolVal").textContent = Math.round(s.audio.volume * 100) + "%";
      document.getElementById("audioStatus").textContent =
        s.audio.receiving ? `Audio: Receiving (${s.audio.rx_kbps} kbps)` :
        (s.audio.streaming ? `Audio: Streaming (${s.audio.tx_kbps} kbps)` :
        (s.audio.error ? "Audio: Setup needed (see log)" : "Audio: Idle"));
    }

    const tb = document.getElementById("transfersBox");
    tb.innerHTML = "";
    (s.transfers || []).forEach(t => {
      const row = document.createElement("div");
      row.style = "background:#2e2e2e;border-radius:6px;padding:7px 10px;margin-bottom:5px;font-size:12px;";
      const dir = t.direction === "send" ? "↑" : "↓";
      const active = t.status === "sending" || t.status === "receiving";
      const label = t.status === "ready_paste" ? "READY TO PASTE (Ctrl+V / Cmd+V)" : (active ? `${t.pct}% • ${t.speed_mbps} MB/s` : t.status);
      row.innerHTML = `<div style="display:flex;justify-content:space-between;align-items:center;">
        <strong>${dir} ${t.name} (${t.peer})</strong>
        <span>${label} ${active ? `<button class="danger" style="padding:2px 6px;font-size:11px;margin-left:6px;" onclick="cancelTransfer('${t.id}')">Cancel</button>` : ""}</span>
      </div>`;
      tb.appendChild(row);
    });

    const box = document.getElementById("peers");
    box.innerHTML = "";
    s.peers.forEach((p, idx) => {
      const div = document.createElement("div");
      const isAct = (s.active_target === p.name) || (p.is_self && !s.active_target && !s.controlled_by);
      div.className = "peer" + (isAct ? " active" : (p.connected ? " connected" : ""));
      const lat = p.is_self ? p.screen : (p.connected ? (p.latency_ms !== null ? p.latency_ms + " ms" : "Connected") : "Disconnected");
      let btns = "";
      if (idx > 0) btns += `<button onclick="movePeer('${p.name}', -1)">◀</button> `;
      if (idx < s.peers.length - 1) btns += `<button onclick="movePeer('${p.name}', 1)">▶</button> `;
      if (!p.is_self && p.connected) btns += `<button class="primary" onclick="pickFile('${p.name}')">Send File</button> `;
      if (!p.is_self && !p.connected) btns += `<button class="danger" onclick="removePeer('${p.name}')">✕</button>`;
      div.innerHTML = `
        <div class="os">${p.platform}${p.is_self ? " (This PC)" : ""}</div>
        <div class="name">${p.name}</div>
        <div class="meta ${p.connected ? "" : "off"}">${p.ip} • ${lat}</div>
        <div>${btns}</div>
      `;
      box.appendChild(div);
      if (idx < s.peers.length - 1) {
        const arr = document.createElement("span");
        arr.className = "arrow";
        arr.textContent = "⇄";
        box.appendChild(arr);
      }
    });

    const logBox = document.getElementById("logBox");
    logBox.textContent = s.logs.join("\n");
    logBox.scrollTop = logBox.scrollHeight;
  } catch (e) {}
}
refresh();
setInterval(refresh, 1000);
</script>
</body>
</html>
"""


class MWBWebUI:
    def __init__(self, config: AppConfig, engine: MWBEngine, port: int = WEB_PORT) -> None:
        self.config = config
        self.engine = engine
        self.port = port
        self.logs: List[str] = []
        self._log_lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None

        self.engine.on_log = self._add_log

    def _add_log(self, msg: str) -> None:
        with self._log_lock:
            self.logs.append(msg)
            if len(self.logs) > 200:
                self.logs = self.logs[-200:]

    def start_server(self, open_browser: bool = True) -> None:
        ui_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def _send_json(self, data: dict, code: int = 200) -> None:
                raw = json.dumps(data).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                return json.loads(raw.decode("utf-8"))

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                if parsed.path == "/":
                    raw = HTML_PAGE.encode("utf-8")
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                if parsed.path == "/api/state":
                    eng = ui_ref.engine
                    if not eng.is_running:
                        banner = "Service Stopped"
                    elif eng.active_remote_target:
                        banner = f"Controlling → {eng.active_remote_target}"
                    elif eng.controlled_by_peer:
                        banner = f"Controlled by ← {eng.controlled_by_peer}"
                    else:
                        banner = "Active • Local Control"
                    with ui_ref._log_lock:
                        logs = list(ui_ref.logs)
                    self._send_json(
                        {
                            "ip": get_local_ip(),
                            "running": eng.is_running,
                            "banner": banner,
                            "active_target": eng.active_remote_target,
                            "controlled_by": eng.controlled_by_peer,
                            "peers": eng.get_peers_snapshot(),
                            "transfers": eng.get_transfers_snapshot(),
                            "audio": eng.audio.get_status(),
                            "logs": logs,
                            "config": {
                                "machine_name": ui_ref.config.machine_name,
                                "security_key": ui_ref.config.security_key,
                                "mouse_speed": ui_ref.config.mouse_speed,
                                "swap_ctrl_cmd": ui_ref.config.swap_ctrl_cmd,
                                "share_clipboard": ui_ref.config.share_clipboard,
                                "share_files": ui_ref.config.share_files,
                                "block_corners": ui_ref.config.block_corners,
                                "wrap_edges": ui_ref.config.wrap_edges,
                                "download_dir": ui_ref.config.download_dir,
                            },
                        }
                    )
                    return
                self.send_error(HTTPStatus.NOT_FOUND)

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                eng = ui_ref.engine
                if parsed.path == "/api/toggle":
                    if eng.is_running:
                        eng.stop()
                    else:
                        eng.start()
                    self._send_json({"ok": True})
                elif parsed.path == "/api/gen_key":
                    self._send_json({"key": generate_security_key()})
                elif parsed.path == "/api/apply_key":
                    body = self._read_json()
                    eng.update_security_key(str(body.get("key", "")))
                    self._send_json({"ok": True})
                elif parsed.path == "/api/save_name":
                    body = self._read_json()
                    name = str(body.get("name", "")).strip()
                    if name:
                        old = ui_ref.config.machine_name
                        ui_ref.config.machine_name = name
                        if old in ui_ref.config.machine_order:
                            ui_ref.config.machine_order[ui_ref.config.machine_order.index(old)] = name
                        else:
                            ui_ref.config.machine_order.insert(0, name)
                        ui_ref.config.save()
                        if eng.is_running:
                            eng.stop()
                            eng.start()
                    self._send_json({"ok": True})
                elif parsed.path == "/api/connect":
                    body = self._read_json()
                    raw = str(body.get("ip", "")).strip()
                    if raw:
                        if ":" in raw:
                            ip, port_s = raw.rsplit(":", 1)
                            eng.connect_to_ip(ip, int(port_s))
                        else:
                            eng.connect_to_ip(raw, DEFAULT_TCP_PORT)
                    self._send_json({"ok": True})
                elif parsed.path == "/api/move":
                    body = self._read_json()
                    eng.move_machine_in_order(str(body.get("name", "")), int(body.get("dir", 0)))
                    self._send_json({"ok": True})
                elif parsed.path == "/api/remove":
                    body = self._read_json()
                    eng.remove_machine(str(body.get("name", "")))
                    self._send_json({"ok": True})
                elif parsed.path == "/api/settings":
                    body = self._read_json()
                    for k in (
                        "mouse_speed",
                        "swap_ctrl_cmd",
                        "share_clipboard",
                        "share_files",
                        "block_corners",
                        "wrap_edges",
                    ):
                        if k in body:
                            setattr(ui_ref.config, k, body[k])
                    ui_ref.config.save()
                    self._send_json({"ok": True})
                elif parsed.path == "/api/cancel_transfer":
                    body = self._read_json()
                    eng.cancel_transfer(str(body.get("id", "")))
                    self._send_json({"ok": True})
                elif parsed.path == "/api/audio":
                    body = self._read_json()
                    eng.apply_audio_settings(
                        receive_enabled=body.get("receive_enabled"),
                        stream_enabled=body.get("stream_enabled"),
                        volume=body.get("volume"),
                    )
                    self._send_json({"ok": True})
                elif parsed.path == "/api/send_file":
                    from urllib.parse import parse_qs

                    qs = parse_qs(parsed.query)
                    peer = qs.get("peer", [""])[0]
                    fname = os.path.basename(qs.get("name", ["upload.bin"])[0]) or "upload.bin"
                    length = int(self.headers.get("Content-Length", "0"))
                    data = self.rfile.read(length) if length > 0 else b""
                    tmp_dir = Path(tempfile.mkdtemp(prefix="mwb_up_"))
                    fpath = tmp_dir / fname
                    fpath.write_bytes(data)
                    eng.send_file_to_peer(peer, str(fpath))
                    self._send_json({"ok": True})
                else:
                    self.send_error(HTTPStatus.NOT_FOUND)

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        if self.config.auto_start_service:
            self.engine.start()
        url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._add_log(f"Web UI ready at {url}")
        if open_browser:
            webbrowser.open(url)
        try:
            self._server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.stop_server()

    def stop_server(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        self.engine.stop()
