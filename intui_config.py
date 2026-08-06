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

# --- Behaviour --------------------------------------------------------------
REQUEST_TIMEOUT = float(os.getenv("INTUI_TIMEOUT", "30"))
REQUEST_DELAY = float(os.getenv("INTUI_REQUEST_DELAY", "0.8"))  # be polite
MAX_DETAIL_FETCH = int(os.getenv("INTUI_MAX_DETAIL_FETCH", "150"))
TIMEZONE = os.getenv("INTUI_TIMEZONE", "Africa/Cairo")

# --- Pagination -------------------------------------------------------------
# The orders list is paged. Most Intui portal builds use ?page=N, but some use
# an ?offset=N cursor. Set INTUI_PAGINATION_PARAM to "page" or "offset".
#   page   -> ?page=2, ?page=3, ...            (page 1 sends no param)
#   offset -> ?offset=<PAGE_SIZE>, ?offset=2*PAGE_SIZE, ...  (page 1 -> offset 0)
# Run intui_probe_portal / open the list page and inspect the "next page" link
# to confirm which one this account uses, then set it here.
PAGINATION_PARAM = os.getenv("INTUI_PAGINATION_PARAM", "page").strip().lower()
# Rows per list page — only used to translate a page number into an offset when
# PAGINATION_PARAM == "offset".
PAGE_SIZE = int(os.getenv("INTUI_PAGE_SIZE", "20"))

# --- Cloudflare / TLS impersonation ----------------------------------------
# fleet.intui.travel is behind Cloudflare, which fingerprints the TLS/HTTP2
# handshake. A plain httpx client gets the "Just a moment..." JS challenge even
# with a valid cf_clearance cookie. orders_cf.py uses curl_cffi to impersonate a
# real Chrome handshake so the cookie is accepted. Set this to match the Chrome
# that minted your cf_clearance (e.g. "chrome131", "chrome124"); "chrome" picks
# curl_cffi's current default. Only orders_cf.py reads this.
IMPERSONATE = os.getenv("INTUI_IMPERSONATE", "chrome").strip()

# --- Watch poller reliability (watch.py) ------------------------------------
# On a failed poll the watcher retries with exponential backoff:
#   delay = min(BACKOFF_CAP, BACKOFF_BASE * 2 ** (attempt - 1))
# After MAX_RETRIES consecutive failures a single poll is abandoned (loop mode
# then waits for the next interval; --once exits non-zero).
WATCH_MAX_RETRIES = int(os.getenv("INTUI_WATCH_MAX_RETRIES", "5"))
WATCH_BACKOFF_BASE = float(os.getenv("INTUI_WATCH_BACKOFF_BASE", "5"))
WATCH_BACKOFF_CAP = float(os.getenv("INTUI_WATCH_BACKOFF_CAP", "300"))
# Optional webhook fired when the portal repeatedly returns auth errors, so a
# dead session cookie pages a human instead of failing silently. Any endpoint
# that accepts a JSON POST works (Slack/Teams/Discord/WhatsApp gateway/custom).
ALERT_WEBHOOK = os.getenv("INTUI_ALERT_WEBHOOK", "").strip()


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
