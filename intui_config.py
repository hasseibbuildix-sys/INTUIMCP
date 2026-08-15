"""Central configuration for the Intui Fleet MCP server.

All secrets live in .env (never in code, never in the Google Sheet).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# --- Portal endpoints -------------------------------------------------------
PORTAL_ROOT = os.getenv("INTUI_PORTAL_ROOT", "https://fleet.intui.travel").rstrip("/")
LOCALE = os.getenv("INTUI_LOCALE", "en")

ORDERS_LIST_URL = f"{PORTAL_ROOT}/{LOCALE}/orders/"
ORDER_DETAIL_URL = f"{PORTAL_ROOT}/{LOCALE}/orders_info/"
AUTH_URL = f"{PORTAL_ROOT}/{LOCALE}/auth/"
APIFLEET_URL = f"{PORTAL_ROOT}/{LOCALE}/apifleet/"

USER_AGENT = os.getenv(
    "INTUI_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36",
)

# --- Backend selection ------------------------------------------------------
# "web"  -> authenticated session against the fleet portal (works today)
# "api"  -> official Intui Fleet API (switch once TransferPartner@intui.travel
#           issues your API credentials)
BACKEND = os.getenv("INTUI_BACKEND", "web").strip().lower()

# --- Web backend auth -------------------------------------------------------
# Preferred: paste the session cookie from your logged-in browser.
# Alternative: supply login + password and let the client post the auth form.
SESSION_COOKIE = os.getenv("INTUI_SESSION_COOKIE", "").strip()
LOGIN = os.getenv("INTUI_LOGIN", "").strip()
PASSWORD = os.getenv("INTUI_PASSWORD", "").strip()

# --- API backend auth -------------------------------------------------------
API_BASE = os.getenv("INTUI_API_BASE", "").rstrip("/")
API_KEY = os.getenv("INTUI_API_KEY", "").strip()
API_LOGIN = os.getenv("INTUI_API_LOGIN", "").strip()

# --- Google Sheets ----------------------------------------------------------
GOOGLE_CREDENTIALS_FILE = os.getenv(
    "GOOGLE_CREDENTIALS_FILE", str(BASE_DIR / "service_account.json")
)
SPREADSHEET_ID = os.getenv("GOOGLE_SPREADSHEET_ID", "").strip()
ORDERS_TAB = os.getenv("GOOGLE_ORDERS_TAB", "Orders")
CHANGELOG_TAB = os.getenv("GOOGLE_CHANGELOG_TAB", "Change_Log")
WRITE_CHANGELOG = os.getenv("GOOGLE_WRITE_CHANGELOG", "true").lower() == "true"

# --- Local state ------------------------------------------------------------
STATE_DB = os.getenv("INTUI_STATE_DB", str(BASE_DIR / "state" / "orders.sqlite3"))

# --- Ollama (local model driving the MCP tools, see launch.py) ---------------
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "qwen3:8b").strip()
OLLAMA_TEMPERATURE = float(os.getenv("OLLAMA_TEMPERATURE", "0.1"))
OLLAMA_NUM_CTX = int(os.getenv("OLLAMA_NUM_CTX", "8192"))
OLLAMA_KEEP_ALIVE = os.getenv("OLLAMA_KEEP_ALIVE", "10m").strip()
OLLAMA_TIMEOUT = float(os.getenv("OLLAMA_TIMEOUT", "300"))
# Tool output is fed back into a local model with a modest context window.
AGENT_MAX_TOOL_CHARS = int(os.getenv("INTUI_AGENT_MAX_TOOL_CHARS", "6000"))
AGENT_MAX_STEPS = int(os.getenv("INTUI_AGENT_MAX_STEPS", "8"))

# --- Behaviour --------------------------------------------------------------
REQUEST_TIMEOUT = float(os.getenv("INTUI_TIMEOUT", "30"))
REQUEST_DELAY = float(os.getenv("INTUI_REQUEST_DELAY", "0.8"))  # be polite
MAX_DETAIL_FETCH = int(os.getenv("INTUI_MAX_DETAIL_FETCH", "150"))
TIMEZONE = os.getenv("INTUI_TIMEZONE", "Africa/Cairo")


@dataclass
class ConfigIssue:
    level: str
    message: str


def validate() -> list[ConfigIssue]:
    """Return a list of configuration problems, worst first. Empty == healthy."""
    issues: list[ConfigIssue] = []

    if BACKEND == "web":
        if not SESSION_COOKIE and not (LOGIN and PASSWORD):
            issues.append(
                ConfigIssue(
                    "error",
                    "No portal auth configured. Set INTUI_SESSION_COOKIE (recommended) "
                    "or INTUI_LOGIN + INTUI_PASSWORD in .env.",
                )
            )
    elif BACKEND == "api":
        if not API_BASE or not API_KEY:
            issues.append(
                ConfigIssue(
                    "error",
                    "Backend is 'api' but INTUI_API_BASE / INTUI_API_KEY are missing. "
                    f"Request credentials at {APIFLEET_URL} or TransferPartner@intui.travel.",
                )
            )
    else:
        issues.append(ConfigIssue("error", f"Unknown INTUI_BACKEND '{BACKEND}'. Use 'web' or 'api'."))

    if not SPREADSHEET_ID:
        issues.append(ConfigIssue("error", "GOOGLE_SPREADSHEET_ID is not set in .env."))
    if not Path(GOOGLE_CREDENTIALS_FILE).exists():
        issues.append(
            ConfigIssue(
                "error",
                f"Service account file not found at {GOOGLE_CREDENTIALS_FILE}. "
                "Download it from Google Cloud Console and share the Sheet with its client_email.",
            )
        )
    return issues
