#!/usr/bin/env bash
# One-time workstation setup for apkfleet. Debian / Ubuntu.
# Everything here is idempotent; re-running is safe.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "==> System packages"
sudo apt-get update
# android-sdk-platform-tools-common ships the udev rules that let a non-root
# user talk to an attached device. It deliberately does NOT install the
# distribution's outdated adb binary.
sudo apt-get install -y curl unzip python3-venv android-sdk-platform-tools-common

if ! command -v adb >/dev/null 2>&1; then
  echo "==> platform-tools from Google (distribution adb lags upstream)"
  mkdir -p "$HOME/android-tools"
  cd "$HOME/android-tools"
  curl -fsSLO https://dl.google.com/android/repository/platform-tools-latest-linux.zip
  unzip -oq platform-tools-latest-linux.zip
  LINE='export PATH="$HOME/android-tools/platform-tools:$PATH"'
  grep -qxF "$LINE" "$HOME/.bashrc" || echo "$LINE" >> "$HOME/.bashrc"
  echo "    added to ~/.bashrc - run 'source ~/.bashrc' or open a new shell"
  export PATH="$HOME/android-tools/platform-tools:$PATH"
fi
adb version

echo "==> Python environment"
# Ubuntu 23.04+ enforces PEP 668, so a system-wide pip install is refused.
# The venv is required, not a nicety.
cd "$HERE"
python3 -m venv .venv
.venv/bin/pip install --quiet --upgrade pip
.venv/bin/pip install --quiet -r requirements.txt
.venv/bin/python -c "import androguard.core.apk; print('androguard OK')"

chmod +x "$HERE/apkfleet.py"

echo
echo "Done. Try:  python3 apkfleet.py --check /path/to/bundle"
