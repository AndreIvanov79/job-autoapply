#!/usr/bin/env bash
# For a server without a display: a virtual display + watching the bot's browser through noVNC.
# Install once:  sudo apt install -y xvfb x11vnc novnc websockify
# Connect from your laptop:
#   ssh -L 6080:localhost:6080 user@server
#   open http://localhost:6080/vnc.html  — the bot's browser window is there (log in to sites, solve a captcha)
# Everything listens on localhost only — no outside access except through the SSH tunnel.
set -e
cd "$(dirname "$0")/.."
export DISPLAY=:99
Xvfb :99 -screen 0 1366x900x24 >/dev/null 2>&1 &
sleep 1
x11vnc -display :99 -localhost -forever -shared -nopw -quiet >/dev/null 2>&1 &
websockify --web /usr/share/novnc localhost:6080 localhost:5900 >/dev/null 2>&1 &
echo "noVNC: ssh -L 6080:localhost:6080 <server>, then http://localhost:6080/vnc.html"
exec ./run.sh "$@"
