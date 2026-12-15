#!/usr/bin/env bash
# Setup: virtual environment, dependencies, the browser, settings files.
set -e
cd "$(dirname "$0")"

if ! python3 -c "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)"; then
  echo "Python 3.10+ is required"; exit 1
fi
if ! python3 -m venv --help >/dev/null 2>&1; then
  echo "The venv module is missing. Install it: sudo apt install python3-venv"; exit 1
fi

[ -d .venv ] || python3 -m venv .venv
. .venv/bin/activate
pip install -q -U pip
pip install -q -r requirements.txt
sha1sum requirements.txt | cut -d" " -f1 > .venv/.requirements.sha1
python -m playwright install chromium || echo "⚠ Could not download Chromium — check the network and repeat: .venv/bin/python -m playwright install chromium"

if ! python - <<'PY' >/dev/null 2>&1
import asyncio
from playwright.async_api import async_playwright
async def m():
    async with async_playwright() as p:
        b = await p.chromium.launch(); await b.close()
asyncio.run(m())
PY
then
  echo "⚠ Chromium does not start — system libraries are missing. Run:"
  echo "   sudo .venv/bin/python -m playwright install-deps chromium"
fi

mkdir -p data
[ -f .env ] || cp .env.example .env
[ -f config.yaml ] || cp config.example.yaml config.yaml
[ -f profile.yaml ] || cp profile.example.yaml profile.yaml
chmod +x run.sh scripts/*.sh 2>/dev/null || true

cat <<'TXT'

Done. Next:
  1) fill in .env, config.yaml and profile.yaml (CV_PATH — your resume file or folder!)
  2) ./run.sh check            — check the resumes and AI access
  3) ./run.sh browser          — log in once to the sites you apply on, in the bot's browser
  4) ./run.sh login            — log in to Telegram (by code or QR code)
  5) ./run.sh                  — start
TXT
