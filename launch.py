"""One entry point for running the Intui Fleet MCP server.

    python launch.py check                  # is everything wired up?
    python launch.py ollama                 # chat with a local model + the tools
    python launch.py ollama -p "sync now"   # one-shot, good for scripts
    python launch.py claude                 # config for Claude Desktop / Claude Code
    python launch.py claude --write         # merge it into the Desktop config file
    python launch.py serve                  # raw stdio server (what a client runs)

`ollama` keeps everything on your machine; `claude` hands the same six tools to
Claude. Both talk to the identical server.py — only the model differs.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import intui_config as cfg
from intui_agent import (
    FleetAgent,
    MCPBridge,
    MCPBridgeError,
    OllamaClient,
    OllamaError,
)

SERVER_SCRIPT = cfg.BASE_DIR / "server.py"
DEFAULT_SERVER_NAME = "intui-fleet"

BANNER = "Intui Fleet · local model driving the MCP tools"
HELP = """Commands:
  /tools    list the MCP tools the model can call
  /reset    forget this conversation, keep the connection
  /exit     quit
"""


# --------------------------------------------------------------------------- #
# Terminal helpers
# --------------------------------------------------------------------------- #
def _colour(enabled: bool) -> dict[str, str]:
    if not enabled:
        return {"dim": "", "bold": "", "cyan": "", "yellow": "", "off": ""}
    return {"dim": "\033[2m", "bold": "\033[1m", "cyan": "\033[36m",
            "yellow": "\033[33m", "off": "\033[0m"}


def _use_colour() -> bool:
    return sys.stdout.isatty() and os.getenv("NO_COLOR") is None


# --------------------------------------------------------------------------- #
# claude — client configuration
# --------------------------------------------------------------------------- #
def claude_desktop_config_path() -> Path:
    home = Path.home()
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys.platform.startswith("win"):
        base = os.getenv("APPDATA") or str(home / "AppData" / "Roaming")
        return Path(base) / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


def server_entry(python: str | None = None) -> dict[str, Any]:
    """The MCP server block every Claude client understands."""
    return {
        "command": python or sys.executable,
        "args": [str(SERVER_SCRIPT)],
    }


def cmd_claude(args: argparse.Namespace) -> int:
    c = _colour(_use_colour())
    entry = server_entry(args.python)
    block = {"mcpServers": {args.name: entry}}
    target = Path(args.config) if args.config else claude_desktop_config_path()

    print(f"{c['bold']}Claude Desktop{c['off']} — {target}")
    print(json.dumps(block, indent=2))
    print(f"\n{c['bold']}Claude Code{c['off']} — run:")
    print(f"  claude mcp add {args.name} -- {entry['command']} {entry['args'][0]}")
    print(f"\n{c['dim']}Credentials stay in {cfg.BASE_DIR / '.env'}; the server loads them "
          f"itself, so none are written into the client config.{c['off']}")

    if not args.write:
        print(f"\nRe-run with {c['bold']}--write{c['off']} to merge this into the Desktop config.")
        return 0

    existing: dict[str, Any] = {}
    if target.exists():
        try:
            existing = json.loads(target.read_text(encoding="utf-8") or "{}")
        except json.JSONDecodeError as exc:
            print(f"\n{target} is not valid JSON ({exc}). Fix or move it, then retry.",
                  file=sys.stderr)
            return 1
        backup = target.with_suffix(target.suffix + ".bak")
        shutil.copy2(target, backup)
        print(f"\nBacked up existing config to {backup}")

    servers = existing.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        print(f"\n'mcpServers' in {target} is not an object. Fix it by hand.", file=sys.stderr)
        return 1

    action = "Updated" if args.name in servers else "Added"
    servers[args.name] = entry
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    print(f"{action} '{args.name}' in {target}")
    print("Restart Claude Desktop to pick it up.")
    return 0


# --------------------------------------------------------------------------- #
# serve — the raw stdio server
# --------------------------------------------------------------------------- #
def cmd_serve(_: argparse.Namespace) -> int:
    import server  # noqa: PLC0415 - imported late so other commands stay light

    server.mcp.run()
    return 0


# --------------------------------------------------------------------------- #
# check — does any of this work?
# --------------------------------------------------------------------------- #
async def _check(args: argparse.Namespace) -> int:
    c = _colour(_use_colour())
    ok = True

    print(f"{c['bold']}Configuration{c['off']}")
    issues = cfg.validate()
    if issues:
        ok = False
        for issue in issues:
            print(f"  [{issue.level}] {issue.message}")
    else:
        print(f"  backend={cfg.BACKEND} portal={cfg.PORTAL_ROOT} — OK")

    print(f"\n{c['bold']}MCP server{c['off']}  ({SERVER_SCRIPT})")
    try:
        async with MCPBridge(python=args.python) as bridge:
            for tool in bridge.tools:
                print(f"  {tool.name:<22} {tool.description[:60]}")
            print(f"  {len(bridge.tools)} tool(s) exposed — OK")
    except MCPBridgeError as exc:
        ok = False
        print(f"  FAILED — {exc}")

    print(f"\n{c['bold']}Ollama{c['off']}  ({args.host or cfg.OLLAMA_HOST})")
    try:
        async with OllamaClient(host=args.host, model=args.model) as ollama:
            notes = await ollama.preflight()
            print(f"  model={ollama.model} — OK")
            for note in notes:
                ok = False
                print(f"  {c['yellow']}warning{c['off']}: {note}")
    except OllamaError as exc:
        ok = False
        print(f"  FAILED — {exc}")

    print(f"\n{'All good.' if ok else 'Fix the items above, then re-run `python launch.py check`.'}")
    return 0 if ok else 1


def cmd_check(args: argparse.Namespace) -> int:
    return asyncio.run(_check(args))


# --------------------------------------------------------------------------- #
# ollama — chat / one-shot
# --------------------------------------------------------------------------- #
async def _ollama(args: argparse.Namespace) -> int:
    c = _colour(_use_colour())
    quiet = args.quiet

    def on_event(kind: str, text: str) -> None:
        if quiet:
            return
        if kind == "tool":
            print(f"{c['cyan']}→ {text}{c['off']}", flush=True)
        elif kind == "result":
            first = text.splitlines()[0] if text else ""
            extra = f" (+{len(text.splitlines()) - 1} more lines)" if "\n" in text else ""
            print(f"{c['dim']}  {first[:100]}{extra}{c['off']}", flush=True)
        else:
            print(f"{c['yellow']}! {text}{c['off']}", flush=True)

    try:
        async with OllamaClient(host=args.host, model=args.model) as ollama:
            for note in await ollama.preflight():
                print(f"{c['yellow']}warning: {note}{c['off']}", file=sys.stderr)

            async with MCPBridge(python=args.python) as bridge:
                agent = FleetAgent(ollama=ollama, bridge=bridge, max_steps=args.max_steps)

                if args.prompt:
                    print(await agent.ask(args.prompt, on_event))
                    return 0

                print(f"{c['bold']}{BANNER}{c['off']}")
                print(f"{c['dim']}model={ollama.model}  tools="
                      f"{len(bridge.tools)}  /help for commands{c['off']}\n")
                while True:
                    try:
                        line = input(f"{c['bold']}you ›{c['off']} ").strip()
                    except (EOFError, KeyboardInterrupt):
                        print()
                        return 0
                    if not line:
                        continue
                    if line in ("/exit", "/quit"):
                        return 0
                    if line == "/help":
                        print(HELP)
                        continue
                    if line == "/reset":
                        agent.reset()
                        print(f"{c['dim']}conversation cleared{c['off']}")
                        continue
                    if line == "/tools":
                        for tool in bridge.tools:
                            print(f"  {tool.name:<22} {tool.description[:60]}")
                        continue
                    try:
                        answer = await agent.ask(line, on_event)
                    except OllamaError as exc:
                        print(f"{c['yellow']}{exc}{c['off']}", file=sys.stderr)
                        continue
                    print(f"\n{answer}\n")
    except (OllamaError, MCPBridgeError) as exc:
        print(f"{exc}", file=sys.stderr)
        return 1
    return 0


def cmd_ollama(args: argparse.Namespace) -> int:
    return asyncio.run(_ollama(args))


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="launch.py",
        description="Launch the Intui Fleet MCP server for Ollama or Claude.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    sub = ap.add_subparsers(dest="command", required=True)

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--python", default=None,
                        help="Interpreter used to run server.py (default: this one)")

    model_opts = argparse.ArgumentParser(add_help=False)
    model_opts.add_argument("--model", default=None,
                            help=f"Ollama model (default: {cfg.OLLAMA_MODEL})")
    model_opts.add_argument("--host", default=None,
                            help=f"Ollama host (default: {cfg.OLLAMA_HOST})")

    p_ollama = sub.add_parser("ollama", parents=[common, model_opts],
                              help="Chat with a local Ollama model that can call the tools")
    p_ollama.add_argument("-p", "--prompt", default=None,
                          help="Run one prompt and exit instead of opening the chat loop")
    p_ollama.add_argument("-q", "--quiet", action="store_true",
                          help="Hide tool-call tracing; print only the answer")
    p_ollama.add_argument("--max-steps", type=int, default=cfg.AGENT_MAX_STEPS,
                          help="Max tool round-trips per question")
    p_ollama.set_defaults(func=cmd_ollama)

    p_claude = sub.add_parser("claude", parents=[common],
                              help="Print (or write) the Claude Desktop / Claude Code config")
    p_claude.add_argument("--write", action="store_true",
                          help="Merge the entry into the Claude Desktop config file")
    p_claude.add_argument("--name", default=DEFAULT_SERVER_NAME,
                          help=f"Server name in the config (default: {DEFAULT_SERVER_NAME})")
    p_claude.add_argument("--config", default=None,
                          help="Write to this config file instead of the platform default")
    p_claude.set_defaults(func=cmd_claude)

    p_check = sub.add_parser("check", parents=[common, model_opts],
                             help="Verify .env, the MCP server and Ollama")
    p_check.set_defaults(func=cmd_check)

    p_serve = sub.add_parser("serve", parents=[common],
                             help="Run the MCP server on stdio (for MCP clients)")
    p_serve.set_defaults(func=cmd_serve)
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
