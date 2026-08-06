"""HTTP client for the Intui Fleet portal.

Two backends:
  * web  - authenticated session against fleet.intui.travel (cookie or form login)
  * api  - official Intui Fleet API (fill in once credentials are issued)

The web backend deliberately discovers order IDs from links on the orders list
page, then reads the *detail* page for each order. Detail pages are far more
stable than list-table column positions, so this survives portal redesigns.
"""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Any

import httpx

import intui_config as cfg

ORDER_ID_RE = re.compile(r"order_id=([A-Za-z0-9\-_]+)", re.IGNORECASE)
ORDER_CODE_RE = re.compile(r"\b(int-\d{5,})\b", re.IGNORECASE)


class IntuiAuthError(RuntimeError):
    """Raised when the portal rejects or has expired our session."""


class IntuiFetchError(RuntimeError):
    """Raised for transport-level failures."""


@dataclass
class RawOrder:
    order_id: str
    url: str
    html: str


def _looks_like_login_page(html: str) -> bool:
    lowered = html.lower()
    markers = ("name=\"password\"", "type=\"password\"", "log-in as supplier", "/auth/")
    hits = sum(1 for m in markers if m in lowered)
    return hits >= 2 and "orders_info" not in lowered


class IntuiClient:
    """Async client. Use as `async with IntuiClient() as c:`."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "IntuiClient":
        headers = {
            "User-Agent": cfg.USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": f"{cfg.LOCALE},en;q=0.8",
        }
        cookies: dict[str, str] = {}
        if cfg.BACKEND == "web" and cfg.SESSION_COOKIE:
            cookies = _parse_cookie_header(cfg.SESSION_COOKIE)
        if cfg.BACKEND == "api" and cfg.API_KEY:
            headers["Authorization"] = f"Bearer {cfg.API_KEY}"

        self._client = httpx.AsyncClient(
            headers=headers,
            cookies=cookies,
            timeout=cfg.REQUEST_TIMEOUT,
            follow_redirects=True,
        )
        if cfg.BACKEND == "web" and not cfg.SESSION_COOKIE and cfg.LOGIN and cfg.PASSWORD:
            await self._form_login()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._client:
            await self._client.aclose()

    # ---------------------------------------------------------------- internals
    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("IntuiClient must be used inside 'async with'.")
        return self._client

    async def _form_login(self) -> None:
        """Post the supplier login form. Credentials come from .env only."""
        try:
            await self.client.get(cfg.AUTH_URL)
            resp = await self.client.post(
                cfg.AUTH_URL,
                data={
                    "login": cfg.LOGIN,
                    "email": cfg.LOGIN,
                    "password": cfg.PASSWORD,
                },
                headers={"Referer": cfg.AUTH_URL},
            )
        except httpx.HTTPError as exc:
            raise IntuiFetchError(f"Login request failed: {exc}") from exc

        if _looks_like_login_page(resp.text):
            raise IntuiAuthError(
                "Form login did not establish a session. The portal may use a CSRF "
                "token or captcha. Use INTUI_SESSION_COOKIE instead: log in with your "
                "browser, open DevTools > Application > Cookies, and copy the cookie header."
            )

    async def _get(self, url: str, params: dict[str, Any] | None = None) -> str:
        try:
            resp = await self.client.get(url, params=params)
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            if code in (401, 403):
                raise IntuiAuthError(
                    f"Portal returned {code} for {url}. Your session cookie has most "
                    "likely expired - refresh INTUI_SESSION_COOKIE in .env."
                ) from exc
            raise IntuiFetchError(f"HTTP {code} for {url}") from exc
        except httpx.HTTPError as exc:
            raise IntuiFetchError(f"Network error for {url}: {exc}") from exc

        if _looks_like_login_page(resp.text):
            raise IntuiAuthError(
                "Portal served the login page instead of the requested page. "
                "Refresh INTUI_SESSION_COOKIE in .env."
            )
        return resp.text

    # ------------------------------------------------------------------- public
    @staticmethod
    def _page_params(page: int) -> dict[str, Any]:
        """Translate a 1-based page number into the portal's pagination query.

        Supports both ?page=N and ?offset=N schemes (selected by
        INTUI_PAGINATION_PARAM). Page 1 sends no pagination param so the very
        first request stays identical to a plain, unparameterised list view.
        """
        if page <= 1:
            return {}
        if cfg.PAGINATION_PARAM == "offset":
            return {"offset": (page - 1) * cfg.PAGE_SIZE}
        return {cfg.PAGINATION_PARAM: page}

    async def fetch_orders_page(self, page: int = 1, extra: dict[str, Any] | None = None) -> str:
        """Return raw HTML of the orders list page."""
        params: dict[str, Any] = self._page_params(page)
        if extra:
            params.update(extra)
        return await self._get(cfg.ORDERS_LIST_URL, params or None)

    async def discover_order_ids(self, pages: int = 1, extra: dict[str, Any] | None = None) -> list[str]:
        """Scan the orders list page(s) and return every order id found, in page order."""
        seen: list[str] = []
        known: set[str] = set()
        for page in range(1, max(1, pages) + 1):
            html = await self.fetch_orders_page(page=page, extra=extra)
            found = ORDER_ID_RE.findall(html) or ORDER_CODE_RE.findall(html)
            new_on_page = 0
            for oid in found:
                key = oid.lower()
                if key not in known:
                    known.add(key)
                    seen.append(oid)
                    new_on_page += 1
            if new_on_page == 0 and page > 1:
                break  # pagination exhausted
            if page < pages:
                await asyncio.sleep(cfg.REQUEST_DELAY)
        return seen

    async def fetch_order(self, order_id: str) -> RawOrder:
        """Return raw HTML of a single order detail page."""
        html = await self._get(cfg.ORDER_DETAIL_URL, {"order_id": order_id})
        url = f"{cfg.ORDER_DETAIL_URL}?order_id={order_id}"
        return RawOrder(order_id=order_id, url=url, html=html)

    async def fetch_orders(self, order_ids: list[str]) -> list[RawOrder]:
        """Sequentially fetch detail pages with a polite delay between requests."""
        out: list[RawOrder] = []
        for i, oid in enumerate(order_ids[: cfg.MAX_DETAIL_FETCH]):
            out.append(await self.fetch_order(oid))
            if i < len(order_ids) - 1:
                await asyncio.sleep(cfg.REQUEST_DELAY)
        return out

    # --------------------------------------------------------------- api backend
    async def api_list_orders(self, **params: Any) -> Any:
        """Placeholder for the official Fleet API.

        Once Intui issues your credentials, the exact method names and payload
        shape are documented inside your supplier account under 'API Fleet'.
        Fill INTUI_API_BASE / INTUI_API_KEY in .env and adjust the path below.
        """
        if not cfg.API_BASE:
            raise IntuiFetchError(
                "API backend not configured. Request access at "
                f"{cfg.APIFLEET_URL} (or email TransferPartner@intui.travel), then set "
                "INTUI_API_BASE and INTUI_API_KEY in .env."
            )
        resp = await self.client.get(f"{cfg.API_BASE}/orders", params=params)
        resp.raise_for_status()
        return resp.json()


def _parse_cookie_header(raw: str) -> dict[str, str]:
    """Accept either a full 'a=1; b=2' cookie header or a single PHPSESSID value."""
    raw = raw.strip().strip('"')
    if "=" not in raw:
        return {"PHPSESSID": raw}
    jar: dict[str, str] = {}
    for part in raw.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        jar[name.strip()] = value.strip()
    return jar
