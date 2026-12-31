"""Microsoft PowerToys Mouse Without Borders-inspired Fluent Dark GUI (Tkinter)."""

from __future__ import annotations

import os
import subprocess
import sys
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Optional

from .config import AppConfig, generate_security_key
from .engine import MWBEngine
from .protocol import DEFAULT_TCP_PORT, get_local_ip

# Fluent Dark Theme Palette
BG_ROOT = "#1A1A1A"
BG_CARD = "#262626"
BG_CARD_ALT = "#2E2E2E"
BORDER_SUBTLE = "#3A3A3A"
ACCENT_BLUE = "#0078D4"
ACCENT_BLUE_LIGHT = "#4CC2FF"
ACCENT_GREEN = "#57C968"
ACCENT_WARN = "#F2B84B"
ACCENT_RED = "#E85C5C"
TEXT_PRIMARY = "#F3F3F3"
TEXT_MUTED = "#A6A6A6"


class MWBWindow:
    def __init__(self, config: AppConfig, engine: MWBEngine) -> None:
        self.config = config
        self.engine = engine

        self.root = tk.Tk()
        self.root.title("Mouse Without Borders — Cross-Platform (Windows ↔ Mac)")
        self.root.geometry("940x790")
        self.root.minsize(840, 690)
        self.root.configure(bg=BG_ROOT)
        self._apply_window_icon()

        self.font_family = "Segoe UI" if sys.platform.startswith("win") else "Helvetica Neue"
        self._configure_styles()

        # Tk variables
        self.var_machine_name = tk.StringVar(value=self.config.machine_name)
        self.var_security_key = tk.StringVar(value=self.config.security_key)
        self.var_connect_ip = tk.StringVar()
        self.var_mouse_speed = tk.DoubleVar(value=self.config.mouse_speed)
        self.var_speed_label = tk.StringVar(value=f"{self.config.mouse_speed:.1f}x")
        self.var_swap_ctrl_cmd = tk.BooleanVar(value=self.config.swap_ctrl_cmd)
        self.var_share_clipboard = tk.BooleanVar(value=self.config.share_clipboard)
        self.var_share_files = tk.BooleanVar(value=self.config.share_files)
        self.var_block_corners = tk.BooleanVar(value=self.config.block_corners)
        self.var_wrap_edges = tk.BooleanVar(value=self.config.wrap_edges)
        self.var_audio_recv = tk.BooleanVar(value=self.config.audio_receive_enabled)
        self.var_audio_stream = tk.BooleanVar(value=self.config.audio_stream_enabled)
        self.var_audio_vol = tk.DoubleVar(value=self.config.audio_volume * 100.0)
        self.var_audio_vol_lbl = tk.StringVar(value=f"{int(round(self.config.audio_volume * 100))}%")
        self.var_audio_status = tk.StringVar(value="Audio: Idle")
        self.var_status = tk.StringVar(value="Starting...")
        self.var_active_banner = tk.StringVar(value="Local Control Active")

        self._build_ui()

        # Wire engine callbacks safely onto Tk main thread
        self.engine.on_state_change = lambda: self._post_ui(self._refresh_state)
        self.engine.on_log = lambda msg: self._post_ui(lambda m=msg: self._append_log(m))
        self.engine.on_file_received = lambda s, p: self._post_ui(
            lambda sender=s, path=p: self._on_file_received_ui(sender, path)
        )
        self.engine.on_transfer_update = lambda items: self._post_ui(
            lambda it=items: self._render_transfers(it)
        )

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _post_ui(self, fn) -> None:
        try:
            self.root.after(0, fn)
        except tk.TclError:
            pass

    def _apply_window_icon(self) -> None:
        base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent.parent))
        icon_png = base / "assets" / "icon.png"
        icon_ico = base / "assets" / "icon.ico"
        try:
            if sys.platform.startswith("win") and icon_ico.exists():
                self.root.iconbitmap(str(icon_ico))
            elif icon_png.exists():
                img = tk.PhotoImage(file=str(icon_png))
                self.root.iconphoto(True, img)
                self._icon_ref = img
        except Exception:
            pass

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure(
            "MWB.Horizontal.TScale",
            background=BG_CARD,
            troughcolor="#3B3B3B",
            sliderlength=18,
        )
        style.configure(
            "MWB.Horizontal.TProgressbar",
            troughcolor="#1B1B1B",
            background=ACCENT_BLUE,
            bordercolor="#1B1B1B",
            lightcolor=ACCENT_BLUE,
            darkcolor=ACCENT_BLUE,
            thickness=10,
        )

    def _make_card(self, parent: tk.Widget, title: str) -> tk.Frame:
        outer = tk.Frame(
            parent,
            bg=BG_CARD,
            highlightbackground=BORDER_SUBTLE,
            highlightthickness=1,
            padx=14,
            pady=12,
        )
        outer.pack(fill="x", pady=(0, 10))
        tk.Label(
            outer,
            text=title,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            font=(self.font_family, 11, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 8))
        return outer

    def _make_btn(
        self,
        parent: tk.Widget,
        text: str,
        command,
        accent: bool = False,
        danger: bool = False,
        padx: int = 12,
        pady: int = 5,
    ) -> tk.Widget:
        bg = ACCENT_BLUE if accent else ("#5C2626" if danger else "#343434")
        active_bg = "#1488E0" if accent else ("#7A3232" if danger else "#444444")
        if sys.platform == "darwin":
            # macOS Cocoa Tk ignores tk.Button bg colors (producing white-on-white text);
            # a styled clickable Label renders crisp dark Fluent buttons on macOS.
            lbl = tk.Label(
                parent,
                text=text,
                bg=bg,
                fg=TEXT_PRIMARY,
                padx=padx,
                pady=pady,
                cursor="pointinghand",
                font=(self.font_family, 9, "bold" if accent else "normal"),
            )
            lbl._mwb_bg = bg  # type: ignore[attr-defined]
            lbl._mwb_hover = active_bg  # type: ignore[attr-defined]
            lbl.bind("<Button-1>", lambda _e, cmd=command: cmd())
            lbl.bind("<Enter>", lambda _e, w=lbl: w.configure(bg=w._mwb_hover))  # type: ignore[attr-defined]
            lbl.bind("<Leave>", lambda _e, w=lbl: w.configure(bg=w._mwb_bg))  # type: ignore[attr-defined]
            return lbl
        return tk.Button(
            parent,
            text=text,
            command=command,
            bg=bg,
            fg=TEXT_PRIMARY,
            activebackground=active_bg,
            activeforeground=TEXT_PRIMARY,
            relief="flat",
            bd=0,
            padx=padx,
            pady=pady,
            cursor="hand2",
            font=(self.font_family, 9, "bold" if accent else "normal"),
        )

    def _build_ui(self) -> None:
        container = tk.Frame(self.root, bg=BG_ROOT, padx=18, pady=14)
        container.pack(fill="both", expand=True)

        # ---- Header ----
        header = tk.Frame(container, bg=BG_ROOT)
        header.pack(fill="x", pady=(0, 12))

        title_col = tk.Frame(header, bg=BG_ROOT)
        title_col.pack(side="left", fill="x", expand=True)
        tk.Label(
            title_col,
            text="Mouse Without Borders",
            bg=BG_ROOT,
            fg=TEXT_PRIMARY,
            font=(self.font_family, 18, "bold"),
        ).pack(anchor="w")
        tk.Label(
            title_col,
            text=f"Your IP: {get_local_ip()}   •   Emergency return: Ctrl + Alt + Esc (or Home)",
            bg=BG_ROOT,
            fg=TEXT_MUTED,
            font=(self.font_family, 9),
        ).pack(anchor="w", pady=(2, 0))

        ctrl_col = tk.Frame(header, bg=BG_ROOT)
        ctrl_col.pack(side="right")
        self.lbl_active_badge = tk.Label(
            ctrl_col,
            textvariable=self.var_active_banner,
            bg="#263B2A",
            fg=ACCENT_GREEN,
            padx=10,
            pady=5,
            font=(self.font_family, 9, "bold"),
        )
        self.lbl_active_badge.pack(side="left", padx=(0, 8))
        self.btn_toggle_service = self._make_btn(
            ctrl_col, "Stop Service", self._toggle_service, accent=True
        )
        self.btn_toggle_service.pack(side="left")

        # ---- Permission Banner (shown only if OS accessibility permission is missing) ----
        self.perm_banner = tk.Frame(
            container,
            bg="#4A3512",
            highlightbackground=ACCENT_WARN,
            highlightthickness=1,
            padx=12,
            pady=8,
        )
        self.var_perm_msg = tk.StringVar(value="")
        tk.Label(
            self.perm_banner,
            textvariable=self.var_perm_msg,
            bg="#4A3512",
            fg="#FFE4A3",
            font=(self.font_family, 9, "bold"),
            anchor="w",
        ).pack(side="left", fill="x", expand=True)
        self._make_btn(
            self.perm_banner,
            "Open Accessibility Settings",
            self._fix_permissions,
            accent=True,
        ).pack(side="right")
        self._perm_visible = False

        # ---- Card 1: Security & Pairing ----
        self.card_sec = self._make_card(container, "1. Security Key & Quick Connect")
        card_sec = self.card_sec
        row1 = tk.Frame(card_sec, bg=BG_CARD)
        row1.pack(fill="x", pady=(0, 8))

        tk.Label(
            row1, text="Security Key:", bg=BG_CARD, fg=TEXT_MUTED, font=(self.font_family, 9)
        ).pack(side="left")
        ent_key = tk.Entry(
            row1,
            textvariable=self.var_security_key,
            bg=BG_CARD_ALT,
            fg=ACCENT_BLUE_LIGHT,
            insertbackground=TEXT_PRIMARY,
            relief="flat",
            font=(self.font_family, 10, "bold"),
            width=20,
        )
        ent_key.pack(side="left", padx=8, ipady=4)
        self._make_btn(row1, "Copy", self._copy_key).pack(side="left", padx=(0, 4))
        self._make_btn(row1, "New Key", self._gen_key).pack(side="left", padx=(0, 4))
        self._make_btn(row1, "Apply Key", self._apply_key, accent=True).pack(side="left", padx=(0, 14))

        tk.Label(
            row1, text="Name:", bg=BG_CARD, fg=TEXT_MUTED, font=(self.font_family, 9)
        ).pack(side="left")
        tk.Entry(
            row1,
            textvariable=self.var_machine_name,
            bg=BG_CARD_ALT,
            fg=TEXT_PRIMARY,
            insertbackground=TEXT_PRIMARY,
            relief="flat",
            font=(self.font_family, 9),
            width=18,
        ).pack(side="left", padx=6, ipady=4)
        self._make_btn(row1, "Save Name", self._save_name).pack(side="left")

        row2 = tk.Frame(card_sec, bg=BG_CARD)
        row2.pack(fill="x")
        tk.Label(
            row2,
            text="Connect by IP (optional if same Wi-Fi auto-discovers):",
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=(self.font_family, 9),
        ).pack(side="left")
        ent_ip = tk.Entry(
            row2,
            textvariable=self.var_connect_ip,
            bg=BG_CARD_ALT,
            fg=TEXT_PRIMARY,
            insertbackground=TEXT_PRIMARY,
            relief="flat",
            font=(self.font_family, 10),
            width=20,
        )
        ent_ip.pack(side="left", padx=8, ipady=4)
        ent_ip.bind("<Return>", lambda _e: self._connect_ip())
        self._make_btn(row2, "Connect", self._connect_ip, accent=True).pack(side="left")
        self._make_btn(row2, "Copy My IP", self._copy_my_ip).pack(side="left", padx=(6, 0))

        # ---- Card 2: Screen Matrix / Device Layout ----
        card_layout = self._make_card(
            container, "2. Device Layout (Arrange Left ↔ Right to match your desk)"
        )
        self.layout_frame = tk.Frame(card_layout, bg=BG_CARD)
        self.layout_frame.pack(fill="x")

        # ---- Card 3: Settings & Mouse Speed ----
        card_cfg = self._make_card(container, "3. Mouse Speed & Cross-Platform Options")

        speed_row = tk.Frame(card_cfg, bg=BG_CARD)
        speed_row.pack(fill="x", pady=(0, 8))
        tk.Label(
            speed_row,
            text="Remote Mouse Speed (increase for Retina Mac displays):",
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            font=(self.font_family, 9),
        ).pack(side="left")
        tk.Scale(
            speed_row,
            from_=0.5,
            to=4.0,
            resolution=0.1,
            orient="horizontal",
            variable=self.var_mouse_speed,
            command=self._on_speed_change,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            troughcolor="#3B3B3B",
            highlightthickness=0,
            showvalue=False,
            length=220,
        ).pack(side="left", padx=12)
        tk.Label(
            speed_row,
            textvariable=self.var_speed_label,
            bg=BG_CARD,
            fg=ACCENT_BLUE_LIGHT,
            font=(self.font_family, 10, "bold"),
            width=5,
        ).pack(side="left")

        toggles_row = tk.Frame(card_cfg, bg=BG_CARD)
        toggles_row.pack(fill="x")
        for text, var in [
            ("Swap Ctrl ↔ Cmd", self.var_swap_ctrl_cmd),
            ("Share Text Clipboard", self.var_share_clipboard),
            ("Copy-Paste Files (Any Size)", self.var_share_files),
            ("Block Screen Corners", self.var_block_corners),
            ("Wrap Mouse Edges", self.var_wrap_edges),
        ]:
            cb = tk.Checkbutton(
                toggles_row,
                text=text,
                variable=var,
                command=self._save_toggles,
                bg=BG_CARD,
                fg=TEXT_PRIMARY,
                selectcolor="#1A1A1A",
                activebackground=BG_CARD,
                activeforeground=TEXT_PRIMARY,
                font=(self.font_family, 9),
            )
            cb.pack(side="left", padx=(0, 12))

        audio_row = tk.Frame(card_cfg, bg=BG_CARD)
        audio_row.pack(fill="x", pady=(8, 0))
        tk.Checkbutton(
            audio_row,
            text="Hear Mac Audio (Headphones)",
            variable=self.var_audio_recv,
            command=self._save_audio,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor="#1A1A1A",
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
            font=(self.font_family, 9),
        ).pack(side="left", padx=(0, 10))
        tk.Checkbutton(
            audio_row,
            text="Stream Mac Audio → PC",
            variable=self.var_audio_stream,
            command=self._save_audio,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            selectcolor="#1A1A1A",
            activebackground=BG_CARD,
            activeforeground=TEXT_PRIMARY,
            font=(self.font_family, 9),
        ).pack(side="left", padx=(0, 10))
        tk.Label(
            audio_row, text="Vol:", bg=BG_CARD, fg=TEXT_MUTED, font=(self.font_family, 9)
        ).pack(side="left")
        tk.Scale(
            audio_row,
            from_=0,
            to=200,
            resolution=5,
            orient="horizontal",
            variable=self.var_audio_vol,
            command=self._on_audio_vol_change,
            bg=BG_CARD,
            fg=TEXT_PRIMARY,
            troughcolor="#3B3B3B",
            highlightthickness=0,
            showvalue=False,
            length=120,
        ).pack(side="left", padx=6)
        tk.Label(
            audio_row,
            textvariable=self.var_audio_vol_lbl,
            bg=BG_CARD,
            fg=ACCENT_BLUE_LIGHT,
            font=(self.font_family, 9, "bold"),
            width=4,
        ).pack(side="left")
        self.lbl_audio_status = tk.Label(
            audio_row,
            textvariable=self.var_audio_status,
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=(self.font_family, 8, "bold"),
        )
        self.lbl_audio_status.pack(side="right")

        # ---- Card 4: File Transfer & Activity Log ----
        card_log = self._make_card(container, "4. File Copy-Paste, Transfers & Activity Log")
        file_row = tk.Frame(card_log, bg=BG_CARD)
        file_row.pack(fill="x", pady=(0, 6))
        tk.Label(
            file_row,
            text=f"Ctrl+C / Cmd+C any file or folder to copy across PCs   •   Downloads: {self.config.download_dir}",
            bg=BG_CARD,
            fg=TEXT_MUTED,
            font=(self.font_family, 9),
        ).pack(side="left", fill="x", expand=True, anchor="w")
        self._make_btn(file_row, "Open Downloads Folder", self._open_downloads).pack(side="right")

        self.transfer_frame = tk.Frame(card_log, bg=BG_CARD)
        self.transfer_frame.pack(fill="x", pady=(0, 6))

        self.txt_log = tk.Text(
            card_log,
            height=7,
            bg="#171717",
            fg="#CFCFCF",
            relief="flat",
            font=("Consolas" if sys.platform.startswith("win") else "Menlo", 9),
            state="disabled",
            wrap="word",
        )
        self.txt_log.pack(fill="both", expand=True)

        # ---- Status Footer ----
        footer = tk.Frame(container, bg=BG_ROOT)
        footer.pack(fill="x")
        tk.Label(
            footer,
            textvariable=self.var_status,
            bg=BG_ROOT,
            fg=TEXT_MUTED,
            font=(self.font_family, 9),
            anchor="w",
        ).pack(side="left")

    # ------------------------------------------------------------------
    # UI Actions
    # ------------------------------------------------------------------
    def _toggle_service(self) -> None:
        if self.engine.is_running:
            self.engine.stop()
        else:
            self.engine.start()
        self._refresh_state()

    def _copy_key(self) -> None:
        self.root.clipboard_clear()
        self.root.clipboard_append(self.var_security_key.get().strip())
        self._append_log("Security key copied to clipboard.")

    def _copy_my_ip(self) -> None:
        ip = get_local_ip()
        self.root.clipboard_clear()
        self.root.clipboard_append(ip)
        self._append_log(f"Local IP ({ip}) copied to clipboard.")

    def _gen_key(self) -> None:
        self.var_security_key.set(generate_security_key())

    def _apply_key(self) -> None:
        key = self.var_security_key.get().strip()
        if len(key) < 4:
            messagebox.showwarning("Security Key", "Please use at least 4 characters.")
            return
        self.engine.update_security_key(key)

    def _save_name(self) -> None:
        name = self.var_machine_name.get().strip()
        if not name:
            return
        old = self.config.machine_name
        self.config.machine_name = name
        if old in self.config.machine_order:
            idx = self.config.machine_order.index(old)
            self.config.machine_order[idx] = name
        else:
            self.config.machine_order.insert(0, name)
        self.config.save()
        if self.engine.is_running:
            self.engine.stop()
            self.engine.start()
        self._append_log(f"Machine name set to '{name}'.")

    def _connect_ip(self) -> None:
        raw = self.var_connect_ip.get().strip()
        if not raw:
            return
        if ":" in raw:
            ip, port_str = raw.rsplit(":", 1)
            port = int(port_str)
        else:
            ip, port = raw, DEFAULT_TCP_PORT
        self._append_log(f"Connecting to {ip}:{port}...")
        self.engine.connect_to_ip(ip, port)

    def _on_speed_change(self, _val: str) -> None:
        val = round(float(self.var_mouse_speed.get()), 1)
        self.var_speed_label.set(f"{val:.1f}x")
        self.config.mouse_speed = val
        self.config.save()

    def _save_toggles(self) -> None:
        self.config.swap_ctrl_cmd = bool(self.var_swap_ctrl_cmd.get())
        self.config.share_clipboard = bool(self.var_share_clipboard.get())
        self.config.share_files = bool(self.var_share_files.get())
        self.config.block_corners = bool(self.var_block_corners.get())
        self.config.wrap_edges = bool(self.var_wrap_edges.get())
        self.config.save()

    def _save_audio(self) -> None:
        self.engine.apply_audio_settings(
            receive_enabled=bool(self.var_audio_recv.get()),
            stream_enabled=bool(self.var_audio_stream.get()),
        )

    def _on_audio_vol_change(self, _val: str) -> None:
        pct = int(round(float(self.var_audio_vol.get())))
        self.var_audio_vol_lbl.set(f"{pct}%")
        self.engine.apply_audio_settings(volume=pct / 100.0)

    def _send_file_dialog(self, peer_name: str) -> None:
        paths = filedialog.askopenfilenames(title=f"Send file(s) to {peer_name}")
        if paths:
            self.engine.send_paths_to_peer(peer_name, list(paths), is_clipboard=False)

    def _send_folder_dialog(self, peer_name: str) -> None:
        folder = filedialog.askdirectory(title=f"Send folder to {peer_name}")
        if folder:
            self.engine.send_paths_to_peer(peer_name, [folder], is_clipboard=False)

    @staticmethod
    def _fmt_bytes(num: int) -> str:
        if num >= 1024**3:
            return f"{num / (1024**3):.2f} GB"
        if num >= 1024**2:
            return f"{num / (1024**2):.1f} MB"
        if num >= 1024:
            return f"{num / 1024:.0f} KB"
        return f"{num} B"

    def _render_transfers(self, items: list[dict]) -> None:
        for child in self.transfer_frame.winfo_children():
            child.destroy()
        for item in items:
            row = tk.Frame(self.transfer_frame, bg=BG_CARD_ALT, padx=8, pady=5)
            row.pack(fill="x", pady=(0, 4))
            direction = "↑" if item["direction"] == "send" else "↓"
            kind = "Clipboard" if item.get("is_clipboard") else "File"
            status = item["status"]
            if status == "ready_paste":
                status_text = "READY TO PASTE (Ctrl+V / Cmd+V)"
                status_color = ACCENT_GREEN
            elif status == "done":
                status_text = "Done"
                status_color = ACCENT_GREEN
            elif status in ("cancelled", "cancelling", "error"):
                status_text = status.capitalize()
                status_color = ACCENT_RED
            else:
                status_text = f"{item['pct']:.1f}% • {self._fmt_bytes(item['done'])} / {self._fmt_bytes(item['total'])} • {item['speed_mbps']} MB/s"
                status_color = ACCENT_BLUE_LIGHT

            top = tk.Frame(row, bg=BG_CARD_ALT)
            top.pack(fill="x")
            tk.Label(
                top,
                text=f"{direction} [{kind}] {item['name']} ({item['peer']})",
                bg=BG_CARD_ALT,
                fg=TEXT_PRIMARY,
                font=(self.font_family, 9, "bold"),
            ).pack(side="left")
            tk.Label(
                top,
                text=status_text,
                bg=BG_CARD_ALT,
                fg=status_color,
                font=(self.font_family, 8, "bold"),
            ).pack(side="right", padx=(8, 0))

            if status in ("sending", "receiving"):
                bar = ttk.Progressbar(
                    row,
                    style="MWB.Horizontal.TProgressbar",
                    maximum=100.0,
                    value=float(item["pct"]),
                )
                bar.pack(fill="x", pady=(4, 0))
                self._make_btn(
                    top,
                    "Cancel",
                    lambda tid=item["id"]: self.engine.cancel_transfer(tid),
                    danger=True,
                    padx=6,
                    pady=1,
                ).pack(side="right", padx=(6, 0))

    def _open_downloads(self) -> None:
        dl = Path(self.config.download_dir)
        dl.mkdir(parents=True, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(str(dl))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(dl)])

    def _on_file_received_ui(self, sender: str, filepath: str) -> None:
        self._append_log(f"File from {sender} saved: {filepath}")

    def _append_log(self, msg: str) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", msg + "\n")
        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _fix_permissions(self) -> None:
        self.engine.backend.prompt_permissions()

    def _poll_permissions(self) -> None:
        ok, msg = self.engine.backend.check_permissions()
        if not ok:
            self.var_perm_msg.set(f"⚠ {msg}")
            if not self._perm_visible:
                self.perm_banner.pack(fill="x", pady=(0, 10), before=self.card_sec)
                self._perm_visible = True
        elif self._perm_visible:
            self.perm_banner.pack_forget()
            self._perm_visible = False

        # Refresh live audio bridge badge
        st = self.engine.audio.get_status()
        if st["receiving"]:
            self.var_audio_status.set(f"Audio: Receiving ({st['rx_kbps']} kbps)")
            self.lbl_audio_status.configure(fg=ACCENT_GREEN)
        elif st["streaming"]:
            self.var_audio_status.set(f"Audio: Streaming → PC ({st['tx_kbps']} kbps)")
            self.lbl_audio_status.configure(fg=ACCENT_BLUE_LIGHT)
        elif st["error"]:
            self.var_audio_status.set("Audio: Setup needed (see log)")
            self.lbl_audio_status.configure(fg=ACCENT_WARN)
        else:
            self.var_audio_status.set("Audio: Idle")
            self.lbl_audio_status.configure(fg=TEXT_MUTED)

        self.root.after(1500, self._poll_permissions)

    def _refresh_state(self) -> None:
        running = self.engine.is_running
        new_bg = "#5C2626" if running else ACCENT_BLUE
        new_hover = "#7A3232" if running else "#1488E0"
        self.btn_toggle_service.configure(
            text="Stop Service" if running else "Start Service",
            bg=new_bg,
        )
        if hasattr(self.btn_toggle_service, "_mwb_bg"):
            self.btn_toggle_service._mwb_bg = new_bg  # type: ignore[attr-defined]
            self.btn_toggle_service._mwb_hover = new_hover  # type: ignore[attr-defined]

        target = self.engine.active_remote_target
        controller = self.engine.controlled_by_peer
        if not running:
            self.var_active_banner.set("Service Stopped")
            self.lbl_active_badge.configure(bg="#3D2626", fg=ACCENT_RED)
        elif target:
            self.var_active_banner.set(f"Controlling → {target}")
            self.lbl_active_badge.configure(bg="#1E364D", fg=ACCENT_BLUE_LIGHT)
        elif controller:
            self.var_active_banner.set(f"Controlled by ← {controller}")
            self.lbl_active_badge.configure(bg="#3B311B", fg=ACCENT_WARN)
        else:
            self.var_active_banner.set("Active • Local Control")
            self.lbl_active_badge.configure(bg="#263B2A", fg=ACCENT_GREEN)

        # Rebuild machine layout cards
        for child in self.layout_frame.winfo_children():
            child.destroy()

        peers = self.engine.get_peers_snapshot()
        connected_count = sum(1 for p in peers if not p["is_self"] and p["connected"])
        self.var_status.set(
            f"Status: {'Running' if running else 'Stopped'}   |   Connected Peers: {connected_count}   |   TCP:{self.config.tcp_port} UDP:{self.config.udp_port}"
        )

        for idx, p in enumerate(peers):
            is_self = p["is_self"]
            connected = p["connected"]
            is_active = (target == p["name"]) or (is_self and not target and not controller)
            border_color = ACCENT_BLUE_LIGHT if is_active else (ACCENT_GREEN if connected else BORDER_SUBTLE)

            card = tk.Frame(
                self.layout_frame,
                bg=BG_CARD_ALT,
                highlightbackground=border_color,
                highlightthickness=2 if is_active else 1,
                padx=12,
                pady=10,
                width=220,
            )
            card.pack(side="left", padx=(0, 10), fill="y")

            badge_text = f"{p['platform']} (This PC)" if is_self else p["platform"]
            tk.Label(
                card,
                text=badge_text,
                bg=BG_CARD_ALT,
                fg=ACCENT_BLUE_LIGHT if is_self else TEXT_MUTED,
                font=(self.font_family, 8, "bold"),
            ).pack(anchor="w")

            tk.Label(
                card,
                text=p["name"],
                bg=BG_CARD_ALT,
                fg=TEXT_PRIMARY,
                font=(self.font_family, 11, "bold"),
            ).pack(anchor="w", pady=(2, 2))

            if is_self:
                sub = f"{p['ip']} • {p['screen']}"
                sub_color = ACCENT_GREEN
            elif connected:
                lat = f"{p['latency_ms']} ms" if p["latency_ms"] is not None else "Connected"
                sub = f"{p['ip']} • {lat}"
                sub_color = ACCENT_GREEN
            else:
                sub = f"{p['ip']} • Disconnected"
                sub_color = ACCENT_WARN

            tk.Label(
                card,
                text=sub,
                bg=BG_CARD_ALT,
                fg=sub_color,
                font=(self.font_family, 8),
            ).pack(anchor="w", pady=(0, 8))

            btn_bar = tk.Frame(card, bg=BG_CARD_ALT)
            btn_bar.pack(fill="x")
            if idx > 0:
                self._make_btn(
                    btn_bar,
                    "◀",
                    lambda n=p["name"]: self.engine.move_machine_in_order(n, -1),
                    padx=7,
                    pady=2,
                ).pack(side="left", padx=(0, 4))
            if idx < len(peers) - 1:
                self._make_btn(
                    btn_bar,
                    "▶",
                    lambda n=p["name"]: self.engine.move_machine_in_order(n, 1),
                    padx=7,
                    pady=2,
                ).pack(side="left", padx=(0, 4))
            if not is_self and connected:
                self._make_btn(
                    btn_bar,
                    "Send File",
                    lambda n=p["name"]: self._send_file_dialog(n),
                    accent=True,
                    padx=8,
                    pady=2,
                ).pack(side="left", padx=(0, 4))
                self._make_btn(
                    btn_bar,
                    "Folder",
                    lambda n=p["name"]: self._send_folder_dialog(n),
                    padx=7,
                    pady=2,
                ).pack(side="left", padx=(0, 4))
            if not is_self and not connected:
                self._make_btn(
                    btn_bar,
                    "✕",
                    lambda n=p["name"]: self.engine.remove_machine(n),
                    danger=True,
                    padx=6,
                    pady=2,
                ).pack(side="right")

            if idx < len(peers) - 1:
                tk.Label(
                    self.layout_frame,
                    text="⇄",
                    bg=BG_CARD,
                    fg=TEXT_MUTED,
                    font=(self.font_family, 14, "bold"),
                ).pack(side="left", padx=(0, 10))

    def _on_close(self) -> None:
        self.engine.stop()
        self.root.destroy()

    def run(self) -> None:
        if self.config.auto_start_service:
            self.engine.start()
        self._refresh_state()
        self._poll_permissions()
        self.root.mainloop()
