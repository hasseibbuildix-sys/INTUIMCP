"""Pytest bootstrap: put the project root on sys.path and make the pure-logic
tests importable even on a machine without the Google client libraries.

The unit tests never make a real Sheets call, but ``intui_sheets`` imports
``gspread`` / ``google-auth`` at module load. When those aren't installed we
register minimal stand-ins so importing the module (to test its pure helpers
like ``build_order_row`` and ``_col``) still works.
"""
from __future__ import annotations

import pathlib
import sys
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))


def _install_gspread_stub() -> None:
    try:
        import gspread  # noqa: F401
        return
    except Exception:  # pragma: no cover - only runs when gspread is absent
        pass

    gspread = types.ModuleType("gspread")
    exceptions = types.ModuleType("gspread.exceptions")

    class APIError(Exception):
        pass

    class WorksheetNotFound(Exception):
        pass

    exceptions.APIError = APIError
    exceptions.WorksheetNotFound = WorksheetNotFound

    class Worksheet:  # placeholder for type annotations only
        pass

    gspread.exceptions = exceptions
    gspread.Worksheet = Worksheet
    gspread.authorize = lambda *a, **k: None
    sys.modules["gspread"] = gspread
    sys.modules["gspread.exceptions"] = exceptions


def _install_google_stub() -> None:
    try:
        from google.oauth2.service_account import Credentials  # noqa: F401
        return
    except Exception:  # pragma: no cover - only runs when google-auth is absent
        pass

    google = sys.modules.get("google") or types.ModuleType("google")
    oauth2 = types.ModuleType("google.oauth2")
    service_account = types.ModuleType("google.oauth2.service_account")

    class Credentials:
        @classmethod
        def from_service_account_file(cls, *a, **k):
            return cls()

    service_account.Credentials = Credentials
    oauth2.service_account = service_account
    google.oauth2 = oauth2
    sys.modules["google"] = google
    sys.modules["google.oauth2"] = oauth2
    sys.modules["google.oauth2.service_account"] = service_account


_install_gspread_stub()
_install_google_stub()
