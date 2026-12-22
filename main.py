"""Entry point for Cross-Platform Mouse Without Borders."""

from __future__ import annotations

import argparse
import signal
import sys
import time

from mwb.config import AppConfig
from mwb.engine import MWBEngine


def main() -> int:
    parser = argparse.ArgumentParser(description="Mouse Without Borders (Windows <-> macOS)")
    parser.add_argument("--headless", action="store_true", help="Run without GUI window")
    parser.add_argument("--web", action="store_true", help="Force browser-based Web UI")
    parser.add_argument("--connect", type=str, default="", help="Optional peer IP to connect immediately")
    parser.add_argument("--key", type=str, default="", help="Override security key")
    args = parser.parse_args()

    config = AppConfig.load()
    if args.key:
        config.security_key = args.key.strip()
        config.save()

    engine = MWBEngine(config=config)

    if args.headless:
        engine.on_log = lambda msg: print(f"[MWB] {msg}", flush=True)
        engine.start()
        if args.connect:
            engine.connect_to_ip(args.connect)

        stop = False

        def handle_sig(_signum, _frame):
            nonlocal stop
            stop = True

        signal.signal(signal.SIGINT, handle_sig)
        signal.signal(signal.SIGTERM, handle_sig)
        while not stop:
            time.sleep(0.5)
        engine.stop()
        return 0

    use_web = args.web
    if not use_web:
        try:
            from mwb.ui import MWBWindow

            win = MWBWindow(config=config, engine=engine)
            if args.connect:
                win.root.after(800, lambda: engine.connect_to_ip(args.connect))
            win.run()
            return 0
        except Exception as exc:
            print(f"[MWB] Desktop UI unavailable ({exc}); launching browser UI...", flush=True)
            use_web = True

    if use_web:
        from mwb.web_ui import MWBWebUI

        web_ui = MWBWebUI(config=config, engine=engine)
        if args.connect:
            engine.connect_to_ip(args.connect)
        web_ui.start_server(open_browser=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
