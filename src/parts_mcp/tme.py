"""Minimal TME API v2 client (OAuth 2.0 client credentials, read-only).

Spec: https://developers.tme.eu/openapi.json  (API v2; tokens created after
14 May 2026 only work with v2). The API has no basket/order endpoints, and this
client never tries to order anything.
"""

from __future__ import annotations

import base64
import threading
import time
from typing import Any, Iterable

import httpx

MAX_BATCH = 50  # symbols[] / mpns[] / amounts[] limit per request


class TmeError(RuntimeError):
    pass


def chunks(items: list[Any], size: int = MAX_BATCH) -> Iterable[list[Any]]:
    for i in range(0, len(items), size):
        yield items[i : i + size]


def normalize_mpn(value: str) -> str:
    """Case/spacing-insensitive form used to compare part numbers."""
    return "".join(ch for ch in value.upper() if ch.isalnum())


class TmeClient:
    def __init__(
        self,
        token: str,
        secret: str,
        *,
        country: str = "PL",
        language: str = "en",
        currency: str = "PLN",
        base_url: str = "https://api.tme.eu",
        min_interval: float = 0.25,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.token = token
        self.secret = secret
        self.country = country
        self.language = language
        self.currency = currency
        self.base_url = base_url.rstrip("/")
        self.min_interval = min_interval
        self._http = httpx.Client(timeout=30, transport=transport)
        self._lock = threading.Lock()
        self._access_token = ""
        self._expires_at = 0.0
        self._last_call = 0.0

    # ------------------------------------------------------------------ auth
    def _fetch_token(self) -> None:
        if not self.token or not self.secret:
            raise TmeError(
                "TME is not configured: set TME_APP_TOKEN and TME_APP_SECRET "
                "(see README, ~/.config/parts-mcp/.env)."
            )
        basic = base64.b64encode(f"{self.token}:{self.secret}".encode()).decode()
        resp = self._http.post(
            f"{self.base_url}/auth/token",
            headers={"Authorization": f"Basic {basic}"},
            data={"grant_type": "client_credentials"},
        )
        data = _json(resp)
        if resp.status_code != 200 or "access_token" not in data:
            raise TmeError(f"TME auth failed ({resp.status_code}): {data.get('message', data)}")
        self._access_token = data["access_token"]
        self._expires_at = time.time() + max(int(data.get("expires_in", 300)) - 30, 10)

    def _bearer(self, force: bool = False) -> str:
        with self._lock:
            if force or not self._access_token or time.time() >= self._expires_at:
                self._fetch_token()
            return self._access_token

    # --------------------------------------------------------------- request
    def get(self, endpoint: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        query: list[tuple[str, Any]] = [("country", self.country)]
        for key, value in (params or {}).items():
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                query.extend((f"{key}[]", v) for v in value)
            elif isinstance(value, bool):
                query.append((key, "true" if value else "false"))
            else:
                query.append((key, value))

        url = f"{self.base_url}/{endpoint.lstrip('/')}"
        force_token = False
        delay = 1.0
        for attempt in range(4):
            self._throttle()
            headers = {
                "Authorization": f"Bearer {self._bearer(force_token)}",
                "Accept-Language": self.language,
                "Accept": "application/json",
            }
            resp = self._http.get(url, params=query, headers=headers)
            if resp.status_code == 401 and not force_token:
                force_token = True
                continue
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                retry_after = resp.headers.get("Retry-After")
                time.sleep(float(retry_after) if retry_after and retry_after.isdigit() else delay)
                delay *= 2
                continue
            break

        data = _json(resp)
        if resp.status_code != 200:
            detail = data.get("error_data") or data.get("errors") or ""
            raise TmeError(
                f"TME API error {resp.status_code} on {endpoint}: {data.get('message', resp.text[:300])} {detail}".strip()
            )
        if str(data.get("status", "OK")).upper() != "OK":
            raise TmeError(f"TME API error on {endpoint}: {data.get('message', data)}")
        return data.get("data", data)

    def _throttle(self) -> None:
        with self._lock:
            wait = self._last_call + self.min_interval - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.time()

    # ------------------------------------------------------------- endpoints
    def products(self, symbols: list[str] | None = None, mpns: list[str] | None = None) -> list[dict]:
        out: list[dict] = []
        key, values = ("symbols", symbols) if symbols else ("mpns", mpns or [])
        for batch in chunks(_dedupe(values)):
            out.extend(_elements(self.get("products", {key: batch})))
        return out

    def product_data(self, symbols: list[str], scope: list[str], amounts: list[int] | None = None) -> list[dict]:
        out: list[dict] = []
        symbols = list(symbols)
        if amounts is not None:
            pairs = list(zip(symbols, amounts))
        else:
            pairs = [(s, None) for s in _dedupe(symbols)]
        for batch in chunks(pairs):
            params: dict[str, Any] = {
                "symbols": [s for s, _ in batch],
                "scope": scope,
                "currency": self.currency,
            }
            # amounts[] is required only for the delivery scopes
            if any(s.startswith("delivery") for s in scope):
                params["amounts"] = [int(a or 1) for _, a in batch]
            out.extend(_elements(self.get("products/data", params)))
        return out

    def search(
        self,
        phrase: str | None,
        *,
        limit: int = 20,
        page: int = 1,
        category_id: int | None = None,
        manufacturer_id: int | None = None,
        in_stock: bool = False,
        sort: str | None = None,
        with_parameters: bool = False,
    ) -> dict:
        scope = ["products", "counters"] + (["parameters"] if with_parameters else [])
        params: dict[str, Any] = {
            "phrase": phrase,
            "category_id": category_id,
            "manufacturer_id": manufacturer_id,
            "limit": max(1, min(int(limit), 100)),
            "page": max(1, int(page)),
            "scope": scope,
        }
        if in_stock:
            params["filter[in_stock]"] = True
        if sort:
            params["sort[property]"] = sort
        return self.get("products/search", params)

    def parameters(self, symbols: list[str]) -> list[dict]:
        out: list[dict] = []
        for batch in chunks(_dedupe(symbols)):
            out.extend(_elements(self.get("products/parameters", {"symbols": batch})))
        return out

    def similar(self, symbol: str) -> list[dict]:
        return _elements(self.get("products/similar", {"symbol": symbol}))

    def related(self, symbol: str) -> list[dict]:
        return _elements(self.get("products/related", {"symbol": symbol}))

    def files(self, symbols: list[str]) -> list[dict]:
        out: list[dict] = []
        for batch in chunks(_dedupe(symbols)):
            out.extend(_elements(self.get("products/files", {"symbols": batch})))
        return out

    def product_url(self, symbol: str) -> str:
        from urllib.parse import quote

        slug = quote(symbol.lower().replace("/", "_"), safe="-_.")
        return f"https://www.tme.eu/{self.country.lower()}/{self.language}/details/{slug}/"


# ---------------------------------------------------------------- helpers
def _json(resp: httpx.Response) -> dict:
    try:
        data = resp.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {"elements": data}


def _elements(data: Any) -> list[dict]:
    """Responses wrap lists as {"elements": [...]} (sometimes nested one level)."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        if isinstance(data.get("elements"), list):
            return data["elements"]
        for key in ("products", "parameters", "files"):
            inner = data.get(key)
            if isinstance(inner, dict) and isinstance(inner.get("elements"), list):
                return inner["elements"]
            if isinstance(inner, list):
                return inner
    return []


def _dedupe(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for v in values:
        v = str(v).strip()
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def compact_product(p: dict) -> dict:
    """Trim a /products or /products/search element to what matters for buying."""
    return {
        "symbol": p.get("symbol"),
        "mpn": (p.get("manufacturer_symbols") or [None])[0],
        "mpns": p.get("manufacturer_symbols") or [],
        "manufacturer": (p.get("manufacturer") or {}).get("name"),
        "description": p.get("description"),
        "category": (p.get("category") or {}).get("name"),
        "minimal_amount": p.get("minimal_amount"),
        "multiples": p.get("multiples"),
        "unit": (p.get("unit") or {}).get("short_name"),
        "status": p.get("product_status") or [],
        "packing": [
            {"type": e.get("translation"), "amount": e.get("amount")}
            for e in ((p.get("packing") or {}).get("elements") or [])
        ],
    }


def compact_price_stock(d: dict) -> dict:
    prices = d.get("prices") or {}
    return {
        "symbol": d.get("symbol"),
        "stock": d.get("stock_quantity"),
        "currency": prices.get("currency"),
        "price_type": prices.get("type"),  # NET or GROSS
        "tax_rate": (prices.get("tax") or {}).get("rate"),
        "tiers": [
            {"from": e.get("amount"), "price": e.get("price"), "special": bool(e.get("special"))}
            for e in sorted(prices.get("elements") or [], key=lambda e: e.get("amount") or 0)
        ],
    }
