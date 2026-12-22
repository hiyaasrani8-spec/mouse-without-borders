#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

echo "=== Building MouseWithoutBorders.app for macOS ==="

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 not found. Install Homebrew and run: brew install python python-tk"
  exit 1
fi

python3 -m venv .venv_build
source .venv_build/bin/activate
pip install --upgrade pip
pip install -r requirements-mac.txt pyinstaller pillow

pyinstaller \
  --noconfirm \
  --clean \
  --windowed \
  --name "MouseWithoutBorders" \
  --icon "assets/icon.icns" \
  --add-data "assets:assets" \
  main.py

cp -R "dist/MouseWithoutBorders.app" "./MouseWithoutBorders.app"
rm -rf .venv_build build dist MouseWithoutBorders.spec

echo ""
echo "DONE! Double-click MouseWithoutBorders.app in this folder."
echo "NOTE: Enable Accessibility & Input Monitoring for MouseWithoutBorders in:"
echo "      System Settings > Privacy & Security"
read -r -p "Press Enter to close..."
