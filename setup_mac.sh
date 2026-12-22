#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 not found. Install via: brew install python python-tk"
  exit 1
fi

python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements-mac.txt

echo ""
echo "Setup complete!"
echo "IMPORTANT on macOS:"
echo "  Go to System Settings > Privacy & Security > Accessibility (and Input Monitoring)"
echo "  and enable Terminal / Python so mouse & keyboard control works."
echo ""
echo "Start the app with: ./run_mac.sh"
