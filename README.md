# INTUIMCP
MCP server for Intui.travel fleet carriers — reads orders, tracks confirmations, cancellations &amp; modifications, and syncs live to Google Sheets.
INTUIMCP is a Model Context Protocol server built for transfer companies operating on the Intui.travel fleet platform. It automates order monitoring by reading order lists and full order detail pages from the supplier portal, detecting field-level changes between syncs, and mirroring everything into a live Google Sheet — one row per order, plus an append-only change log.

What it tracks

Every sync compares each order against the previous snapshot and classifies the change as NEW, CONFIRMED, CANCELLED, DECLINED, COMPLETED, or MODIFIED. Modifications are field-level — you see exactly what changed, for example pickup_datetime: 09:30 → 11:45 or price_gross: 8.32 → 10.50.

Key features

Reads order lists from /en/orders/ and full detail from /en/orders_info/?order_id=…
Label-map parser that survives portal redesigns and maps to canonical order fields
SQLite-backed snapshot store for reliable offline diffing between syncs
Live Google Sheet sync — upsert on Orders tab, append-only Change_Log tab
Two auth backends: portal session cookie (works today) and official Fleet API (ready to wire in when credentials are issued)
Standalone watch.py poller for cron/Task Scheduler continuous sync
6 MCP tools: intui_health_check, intui_list_orders, intui_get_order, intui_sync_orders, intui_get_change_log, intui_probe_portal
Runs against a local Ollama model or against Claude — same server, same tools

Built with: Python · FastMCP / MCP SDK 2.x · httpx · BeautifulSoup4 · gspread · SQLite

## Setup

```bash
pip install -r requirements.txt
cp env.example .env        # then fill in the portal cookie + spreadsheet id
python launch.py check     # verifies .env, the MCP server, and Ollama
```

## Launching

`launch.py` is the single entry point. The MCP server is always the same
`server.py`; only the model on the other end of it changes.

### Ollama (everything stays on your machine)

Install [Ollama](https://ollama.com), then pull a model that supports tool
calling — a model without tool support can chat but cannot run the tools:

```bash
ollama pull qwen3:8b        # or llama3.1:8b, mistral-nemo
python launch.py ollama                       # interactive chat
python launch.py ollama -p "sync my orders"   # one-shot, good for scripts
python launch.py ollama -q -p "what changed today?" | mail -s "Intui" me@example.com
```

Inside the chat: `/tools` lists what the model can call, `/reset` clears the
conversation, `/exit` quits. Tool calls are traced as they happen; `-q` prints
only the final answer. Point at a different model or host with `--model` /
`--host`, or set `OLLAMA_MODEL` / `OLLAMA_HOST` in `.env`.

### Claude Desktop / Claude Code

```bash
python launch.py claude            # print the config and the CLI command
python launch.py claude --write    # merge it into the Desktop config (backs up first)
```

`--write` preserves any MCP servers already configured and writes a `.bak`
alongside the original. Restart Claude Desktop afterwards. For Claude Code, run
the `claude mcp add …` line the command prints. Credentials are never written
into the client config — the server reads them from `.env` itself.

### Raw stdio

`python launch.py serve` (equivalently `python server.py`) runs the server on
stdio for any other MCP client, and
`npx @modelcontextprotocol/inspector python server.py` opens the inspector.
