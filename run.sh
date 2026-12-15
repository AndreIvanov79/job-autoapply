#!/usr/bin/env bash
# ./run.sh             — start the bot
# ./run.sh login       — only log in to Telegram (by code or QR code)
# ./run.sh mcp         — MCP server for Claude / Codex / Gemini
# ./run.sh browser     — open the bot's browser and log in to sites
# ./run.sh check       — check the settings
# ./run.sh try-url URL — debug one application in the console, without Telegram
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  echo "Run ./setup.sh first" >&2; exit 1
fi
. .venv/bin/activate
# install dependencies again if requirements.txt changed after an update
REQ_HASH=$(sha1sum requirements.txt | cut -d' ' -f1)
if [ "$(cat .venv/.requirements.sha1 2>/dev/null)" != "$REQ_HASH" ]; then
  echo "Updating dependencies…" >&2
  pip install -q -r requirements.txt >&2 && echo "$REQ_HASH" > .venv/.requirements.sha1
fi
exec python -m autoapply "$@"
