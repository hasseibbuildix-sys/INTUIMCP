"""Drive the Intui Fleet MCP tools from a local Ollama model.

The MCP server in `server.py` speaks stdio. This module launches it as a
subprocess, translates its tool list into the tool schema Ollama expects, and
runs the call/observe loop so a model running on your own machine can answer
"what changed on my orders today?" without any of the data leaving it.

Nothing here is Ollama-specific about the *tools* — the same server is what
Claude Desktop / Claude Code talk to (see `launch.py claude`).

Usage:
    python launch.py ollama                 # interactive chat
    python launch.py ollama -p "sync now"   # one-shot
"""
from __future__ import annotations

import json
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import httpx

import intui_config as cfg

SERVER_SCRIPT = cfg.BASE_DIR / "server.py"

SYSTEM_PROMPT = """You are the dispatcher's assistant for a transfer company \
working on the Intui.travel fleet platform. You answer by calling the intui_* \
tools — never invent order data, prices or statuses.

Tool guide:
- intui_health_check: run first when something looks broken (auth, Sheet access).
- intui_list_orders: browse orders; set detail=false for a fast id-only listing.
- intui_get_order: full detail for one order id (e.g. int-3605383).
- intui_sync_orders: the main workflow — fetch, diff against the last snapshot,
  write the Google Sheet. Use dry_run=true when the user only wants to preview.
- intui_get_change_log: read already-recorded history without touching the portal.
- intui_probe_portal: only when the parser is missing fields after a redesign.

Call one tool at a time, read its output, then either call another tool or give
a short answer. Report tool errors verbatim — they contain the fix. Times are in
%(tz)s. Keep answers compact: a dispatcher is reading them mid-shift."""


class OllamaError(RuntimeError):
    """Ollama is unreachable, or the model cannot do what we need."""


class MCPBridgeError(RuntimeError):
    """The MCP server could not be launched or queried."""


# --------------------------------------------------------------------------- #
# JSON-schema helpers
# --------------------------------------------------------------------------- #
def _resolve(node: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    """Follow a local '#/$defs/Name' reference one hop."""
    ref = node.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return node
    target: Any = root
    for part in ref[2:].split("/"):
        if not isinstance(target, dict) or part not in target:
            return node
        target = target[part]
    return target if isinstance(target, dict) else node


def flatten_schema(schema: dict[str, Any]) -> tuple[dict[str, Any], Optional[str]]:
    """Unwrap the single `params` object the server's tools take.

    FastMCP exposes `intui_list_orders(params: ListOrdersInput)` as an object
    with one property, `params`, pointing at the real field set. Small local
    models routinely fumble that extra nesting level, so we show them the inner
    object and re-wrap the arguments on the way back. Returns
    (schema_for_the_model, wrapper_key or None).
    """
    props = schema.get("properties")
    if not isinstance(props, dict) or len(props) != 1:
        return schema, None

    key, raw = next(iter(props.items()))
    if not isinstance(raw, dict):
        return schema, None

    inner = _resolve(raw, schema)
    if inner.get("type") != "object" or "properties" not in inner:
        return schema, None

    flat = {k: v for k, v in inner.items() if k != "title"}
    if "$defs" in schema:  # keep nested refs resolvable
        flat.setdefault("$defs", schema["$defs"])
    return flat, key


def _field(obj: Any, *names: str, default: Any = None) -> Any:
    """Read the first attribute that exists.

    MCP SDK 2.x renamed the model fields to snake_case (`input_schema`,
    `is_error`); 1.x uses camelCase. server.py already straddles both SDKs, so
    the bridge does too.
    """
    for name in names:
        value = getattr(obj, name, None)
        if value is not None:
            return value
    return default


def _tool_text(result: Any) -> str:
    """Squash an MCP CallToolResult into plain text for the model."""
    parts: list[str] = []
    for item in getattr(result, "content", None) or []:
        text = getattr(item, "text", None)
        if text:
            parts.append(text)
        elif getattr(item, "type", None):
            parts.append(f"[{item.type} content]")
    if not parts:
        structured = _field(result, "structured_content", "structuredContent")
        if structured:
            parts.append(json.dumps(structured, default=str))
    out = "\n".join(parts).strip() or "(tool returned nothing)"
    if _field(result, "is_error", "isError", default=False):
        out = f"TOOL ERROR: {out}"
    return out


def truncate(text: str, limit: int = 0) -> str:
    limit = limit or cfg.AGENT_MAX_TOOL_CHARS
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated {len(text) - limit} chars — narrow the query]"


# --------------------------------------------------------------------------- #
# MCP side
# --------------------------------------------------------------------------- #
@dataclass
class BridgedTool:
    name: str
    description: str
    schema: dict[str, Any]
    wrapper: Optional[str] = None

    def as_ollama_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.schema,
            },
        }


class MCPBridge:
    """Runs `server.py` over stdio and exposes its tools. Use `async with`."""

    def __init__(self, script: Path | None = None, python: str | None = None) -> None:
        self.script = Path(script or SERVER_SCRIPT)
        self.python = python or sys.executable
        self.tools: list[BridgedTool] = []
        self._stack = AsyncExitStack()
        self._session: Any = None

    async def __aenter__(self) -> "MCPBridge":
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client
        except ImportError as exc:  # pragma: no cover - dependency guard
            raise MCPBridgeError(
                "The MCP SDK is not installed. Run: pip install -r requirements.txt"
            ) from exc

        if not self.script.exists():
            raise MCPBridgeError(f"MCP server script not found: {self.script}")

        params = StdioServerParameters(
            command=self.python,
            args=[str(self.script)],
            cwd=str(self.script.parent),
        )
        try:
            read, write = await self._stack.enter_async_context(stdio_client(params))
            self._session = await self._stack.enter_async_context(ClientSession(read, write))
            await self._session.initialize()
            listing = await self._session.list_tools()
            for tool in listing.tools:
                raw = _field(tool, "input_schema", "inputSchema", default={"type": "object"})
                schema, wrapper = flatten_schema(raw)
                summary = (tool.description or "").strip().split("\n\n")[0]
                self.tools.append(
                    BridgedTool(name=tool.name, description=summary,
                                schema=schema, wrapper=wrapper)
                )
        except Exception as exc:  # noqa: BLE001 - surfaced as a readable message
            # Always unwind the stack: leaving it open strands the server subprocess.
            await self._stack.aclose()
            raise MCPBridgeError(
                f"Could not start the MCP server ({type(exc).__name__}: {exc}). "
                f"Try running `{self.python} {self.script}` directly to see its output."
            ) from exc
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._stack.aclose()

    def tool(self, name: str) -> Optional[BridgedTool]:
        return next((t for t in self.tools if t.name == name), None)

    def ollama_tools(self) -> list[dict[str, Any]]:
        return [t.as_ollama_tool() for t in self.tools]

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        tool = self.tool(name)
        if tool is None:
            known = ", ".join(t.name for t in self.tools)
            return f"TOOL ERROR: no tool named '{name}'. Available tools: {known}"

        payload = {tool.wrapper: arguments} if tool.wrapper else arguments
        try:
            result = await self._session.call_tool(name, payload)
        except Exception as exc:  # noqa: BLE001 - the model gets to see and retry
            return f"TOOL ERROR: {name} failed — {type(exc).__name__}: {exc}"
        return _tool_text(result)


# --------------------------------------------------------------------------- #
# Ollama side
# --------------------------------------------------------------------------- #
class OllamaClient:
    def __init__(self, host: str | None = None, model: str | None = None,
                 timeout: float | None = None) -> None:
        self.host = (host or cfg.OLLAMA_HOST).rstrip("/")
        self.model = model or cfg.OLLAMA_MODEL
        self.timeout = timeout or cfg.OLLAMA_TIMEOUT
        self._client: httpx.AsyncClient | None = None

    @property
    def is_local(self) -> bool:
        return (urlparse(self.host).hostname or "") in {
            "localhost", "127.0.0.1", "::1", "0.0.0.0",
        }

    async def __aenter__(self) -> "OllamaClient":
        # A daemon on this machine must not be routed through HTTP_PROXY.
        self._client = httpx.AsyncClient(
            base_url=self.host, timeout=self.timeout, trust_env=not self.is_local
        )
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._client:
            await self._client.aclose()

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("OllamaClient must be used inside 'async with'.")
        return self._client

    async def list_models(self) -> list[str]:
        try:
            resp = await self.client.get("/api/tags")
            resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise OllamaError(
                f"Ollama is not reachable at {self.host} ({exc}). "
                "Start it with `ollama serve`, or set OLLAMA_HOST in .env."
            ) from exc
        return [m.get("name", "") for m in resp.json().get("models", [])]

    async def capabilities(self) -> list[str]:
        try:
            resp = await self.client.post("/api/show", json={"model": self.model})
            resp.raise_for_status()
        except httpx.HTTPError:
            return []
        return resp.json().get("capabilities", []) or []

    async def preflight(self) -> list[str]:
        """Check the daemon, the model and tool support. Returns warnings."""
        installed = await self.list_models()
        notes: list[str] = []
        if self.model not in installed:
            # Ollama resolves a bare name to ':latest'.
            if f"{self.model}:latest" not in installed and not self.model.endswith(":latest"):
                raise OllamaError(
                    f"Model '{self.model}' is not installed. Run `ollama pull {self.model}`.\n"
                    + ("Installed: " + ", ".join(installed) if installed else
                       "No models are installed yet.")
                )
        caps = await self.capabilities()
        if caps and "tools" not in caps:
            notes.append(
                f"'{self.model}' does not advertise tool calling — it will chat but cannot "
                "run the intui_* tools. Try qwen3:8b, llama3.1:8b or mistral-nemo."
            )
        return notes

    async def chat(self, messages: list[dict[str, Any]],
                   tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "keep_alive": cfg.OLLAMA_KEEP_ALIVE,
            "options": {
                "temperature": cfg.OLLAMA_TEMPERATURE,
                "num_ctx": cfg.OLLAMA_NUM_CTX,
            },
        }
        if tools:
            body["tools"] = tools
        try:
            resp = await self.client.post("/api/chat", json=body)
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            detail = exc.response.text.strip()[:400]
            raise OllamaError(f"Ollama returned {exc.response.status_code}: {detail}") from exc
        except httpx.HTTPError as exc:
            raise OllamaError(
                f"Ollama request failed ({exc}). Is `ollama serve` still running?"
            ) from exc
        return resp.json().get("message", {}) or {}


# --------------------------------------------------------------------------- #
# The loop that joins them
# --------------------------------------------------------------------------- #
def _arguments(call: dict[str, Any]) -> dict[str, Any]:
    """Ollama sends arguments as an object; some builds send a JSON string."""
    raw = (call.get("function") or {}).get("arguments", {})
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


@dataclass
class FleetAgent:
    ollama: OllamaClient
    bridge: MCPBridge
    max_steps: int = cfg.AGENT_MAX_STEPS
    messages: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.messages:
            self.reset()

    def reset(self) -> None:
        self.messages = [
            {"role": "system", "content": SYSTEM_PROMPT % {"tz": cfg.TIMEZONE}}
        ]

    async def ask(self, prompt: str,
                  on_event: Callable[[str, str], None] | None = None) -> str:
        """Run one user turn to completion, including any tool calls."""
        def emit(kind: str, text: str) -> None:
            if on_event:
                on_event(kind, text)

        self.messages.append({"role": "user", "content": prompt})
        tools = self.bridge.ollama_tools()

        for step in range(self.max_steps):
            message = await self.ollama.chat(self.messages, tools)
            calls = message.get("tool_calls") or []
            self.messages.append({
                "role": "assistant",
                "content": message.get("content", "") or "",
                **({"tool_calls": calls} if calls else {}),
            })

            if not calls:
                answer = (message.get("content") or "").strip()
                return answer or "(the model returned an empty answer)"

            for call in calls:
                name = (call.get("function") or {}).get("name", "")
                args = _arguments(call)
                emit("tool", f"{name}({json.dumps(args, default=str)})")
                output = truncate(await self.bridge.call(name, args))
                emit("result", output)
                self.messages.append({
                    "role": "tool",
                    "tool_name": name,
                    "content": output,
                })

        emit("warn", f"Stopped after {self.max_steps} steps.")
        return (
            f"Stopped after {self.max_steps} tool steps without a final answer. "
            "Ask something narrower, or raise INTUI_AGENT_MAX_STEPS in .env."
        )
