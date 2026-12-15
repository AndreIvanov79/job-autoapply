#!/usr/bin/env bash
# Connects the job-autoapply MCP server to the Claude desktop app on Linux:
# adds it to ~/.config/Claude/claude_desktop_config.json (other settings are kept,
# the old file is saved next to it as .bak-DATE) and checks that the server starts.
set -e
cd "$(dirname "$0")/.."
PROJECT="$(pwd)"
CFG_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/Claude"
CFG="$CFG_DIR/claude_desktop_config.json"

if [ ! -x .venv/bin/python ]; then
  echo "Run ./setup.sh first"; exit 1
fi
if ! .venv/bin/python -c "import mcp" 2>/dev/null; then
  echo "Installing dependencies…"
  .venv/bin/pip install -q -r requirements.txt
  sha1sum requirements.txt | cut -d' ' -f1 > .venv/.requirements.sha1
fi

mkdir -p "$CFG_DIR"
if [ -f "$CFG" ]; then
  cp "$CFG" "$CFG.bak-$(date +%Y%m%d-%H%M%S)"
fi

.venv/bin/python - "$CFG" "$PROJECT/run.sh" <<'EOF'
import json, os, sys
path, cmd = sys.argv[1], sys.argv[2]
cfg = {}
if os.path.exists(path) and os.path.getsize(path):
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except json.JSONDecodeError as e:
        sys.exit(f"Cannot read {path}: {e}\nFix the file by hand (a copy is saved next to it) and run again.")
cfg.setdefault("mcpServers", {})["job-autoapply"] = {"command": cmd, "args": ["mcp"]}
with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2, ensure_ascii=False)
print("Written to", path)
EOF

echo "Checking that the server starts…"
if timeout 90 .venv/bin/python - "$PROJECT/run.sh" <<'EOF'
import asyncio, sys
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    params = StdioServerParameters(command=sys.argv[1], args=["mcp"])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print(f"The server works, tools: {len(tools.tools)}")

asyncio.run(main())
EOF
then
  echo
  echo "Done. Quit Claude completely (menu ≡ → File → Quit or Ctrl+Q; closing the window is not enough)"
  echo "and open it again. Check: in a new chat \"+\" → Connectors → job-autoapply should be there."
else
  echo
  echo "⚠ The server did not start. Details: $PROJECT/data/mcp.log"
  exit 1
fi
