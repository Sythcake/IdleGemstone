"""Official Idle Clans API client with retry, rate-limit, and freshness tracking."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from .config import (
    BULK_PRICES_ENDPOINT,
    COMPREHENSIVE_PRICE_ENDPOINT,
    ITEM_PRICE_ENDPOINT,
    ITEMS_METADATA_ENDPOINT,
    MARKET_SETTINGS_ENDPOINT,
)

CACHE_HEADER_NAMES = (
    "Cache-Control",
    "Age",
    "ETag",
    "Last-Modified",
    "Expires",
)


class ApiError(RuntimeError):
    """Raised when an Idle Clans API request fails or returns invalid data."""


@dataclass
class ApiResponseMeta:
    """Freshness and HTTP header metadata captured from an API response."""

    url: str
    status_code: int
    downloaded_at_utc: str
    http_date: Optional[str]
    cache_headers: Dict[str, str] = field(default_factory=dict)
    rate_limit_limit: Optional[str] = None
    rate_limit_remaining: Optional[int] = None
    rate_limit_reset: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "url": self.url,
            "status_code": self.status_code,
            "downloaded_at_utc": self.downloaded_at_utc,
            "http_date": self.http_date,
            "cache_headers": self.cache_headers,
            "rate_limit_limit": self.rate_limit_limit,
            "rate_limit_remaining": self.rate_limit_remaining,
            "rate_limit_reset": self.rate_limit_reset,
        }


@dataclass(frozen=True)
class PriceSnapshot:
    """Latest top-of-book price snapshot from bulk or individual endpoint."""

    item_id: int
    lowest_sell_price: int
    lowest_price_volume: int
    highest_buy_price: int
    highest_price_volume: int
    source: str  # "bulk" or "individual"


@dataclass(frozen=True)
class OrderLevel:
    """Single aggregated price level from the comprehensive order book."""

    price: int
    volume: int


@dataclass(frozen=True)
class OrderBook:
    """Detailed order book from /PlayerMarket/items/prices/latest/comprehensive/{id}."""

    item_id: int
    sells: List[OrderLevel]  # sorted ascending by price (cheapest sells first)
    buys: List[OrderLevel]  # sorted descending by price (highest buys first)


def _safe_int(value: Any, default: int = 0) -> int:
    if value is None or isinstance(value, bool):
        return default
    try:
        num = float(value)
        if math.isnan(num) or math.isinf(num):
            return default
        return int(math.floor(num))
    except (TypeError, ValueError):
        return default


def _parse_iso_utc(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _parse_snapshot(raw: Dict[str, Any], source: str) -> PriceSnapshot:
    item_id = raw.get("itemId")
    if isinstance(item_id, bool) or not isinstance(item_id, int):
        raise ApiError(f"Invalid itemId in price payload: {raw!r}")
    return PriceSnapshot(
        item_id=item_id,
        lowest_sell_price=_safe_int(raw.get("lowestSellPrice"), 0),
        lowest_price_volume=max(0, _safe_int(raw.get("lowestPriceVolume"), 0)),
        highest_buy_price=_safe_int(raw.get("highestBuyPrice"), 0),
        highest_price_volume=max(0, _safe_int(raw.get("highestPriceVolume"), 0)),
        source=source,
    )


def _parse_levels(raw_levels: Any, descending: bool) -> List[OrderLevel]:
    if not isinstance(raw_levels, list):
        return []
    levels: List[OrderLevel] = []
    for entry in raw_levels:
        if not isinstance(entry, dict):
            continue
        price = _safe_int(entry.get("key"), 0)
        volume = _safe_int(entry.get("value"), 0)
        if price > 0 and volume > 0:
            levels.append(OrderLevel(price=price, volume=volume))
    levels.sort(key=lambda lv: lv.price, reverse=descending)
    return levels


class IdleClansClient:
    """Thin, reliable HTTP client for the official Idle Clans API."""

    def __init__(
        self,
        base_url: str,
        timeout_seconds: float = 15.0,
        max_retries: int = 3,
        session: Optional[requests.Session] = None,
        sleep_fn=time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.max_retries = max_retries
        self.session = session or requests.Session()
        self.session.headers.setdefault(
            "User-Agent",
            "IdleClans-GemstoneUpgradeAnalyzer/1.0 (https://github.com)",
        )
        self.session.headers.setdefault("Accept", "application/json")
        self._sleep = sleep_fn
        self._comprehensive_cache: Dict[int, OrderBook] = {}
        self._last_rate_remaining: Optional[int] = None
        self._last_rate_reset: Optional[datetime] = None

        self.stats: Dict[str, int] = {
            "market_settings_requests": 0,
            "bulk_price_requests": 0,
            "individual_price_requests": 0,
            "individual_price_failures": 0,
            "comprehensive_price_requests": 0,
            "comprehensive_price_failures": 0,
            "comprehensive_cache_hits": 0,
            "metadata_requests": 0,
        }

    def _respect_rate_limit(self) -> None:
        if self._last_rate_remaining is None or self._last_rate_remaining > 2:
            return
        if self._last_rate_reset is None:
            return
        wait_seconds = (
            self._last_rate_reset - datetime.now(timezone.utc)
        ).total_seconds()
        if 0 < wait_seconds <= 65:
            print(
                f"  [rate-limit] Remaining={self._last_rate_remaining}; "
                f"waiting {wait_seconds + 0.5:.1f}s for window reset..."
            )
            self._sleep(wait_seconds + 0.5)
            self._last_rate_remaining = None
            self._last_rate_reset = None

    def _update_rate_limit(self, headers: Any) -> Tuple[Optional[str], Optional[int], Optional[str]]:
        limit = headers.get("X-Rate-Limit-Limit")
        rem_raw = headers.get("X-Rate-Limit-Remaining")
        reset_raw = headers.get("X-Rate-Limit-Reset")
        rem: Optional[int] = None
        if rem_raw is not None:
            try:
                rem = int(str(rem_raw).strip())
            except ValueError:
                rem = None
        self._last_rate_remaining = rem
        self._last_rate_reset = _parse_iso_utc(reset_raw)
        return limit, rem, reset_raw

    def _get_json(self, path: str, stat_key: str) -> Tuple[Any, ApiResponseMeta]:
        url = f"{self.base_url}{path}"
        last_error: Optional[Exception] = None

        for attempt in range(self.max_retries + 1):
            self._respect_rate_limit()
            self.stats[stat_key] = self.stats.get(stat_key, 0) + 1
            try:
                resp = self.session.get(url, timeout=self.timeout_seconds)
            except requests.RequestException as exc:
                last_error = exc
                if attempt < self.max_retries:
                    delay = min(16.0, 1.0 * (2**attempt))
                    self._sleep(delay)
                    continue
                raise ApiError(f"Network error calling {url}: {exc}") from exc

            downloaded_at = datetime.now(timezone.utc).isoformat()
            limit, rem, reset_raw = self._update_rate_limit(resp.headers)

            if resp.status_code == 429 and attempt < self.max_retries:
                retry_after = resp.headers.get("Retry-After")
                delay: float
                if retry_after:
                    try:
                        delay = float(retry_after)
                    except ValueError:
                        delay = 5.0
                elif self._last_rate_reset is not None:
                    delay = max(
                        1.0,
                        (
                            self._last_rate_reset - datetime.now(timezone.utc)
                        ).total_seconds()
                        + 0.5,
                    )
                else:
                    delay = min(30.0, 2.0 * (2**attempt))
                self._sleep(min(delay, 65.0))
                last_error = ApiError(f"HTTP 429 rate limited at {url}")
                continue

            if 500 <= resp.status_code < 600 and attempt < self.max_retries:
                delay = min(16.0, 1.0 * (2**attempt))
                self._sleep(delay)
                last_error = ApiError(f"HTTP {resp.status_code} from {url}")
                continue

            if resp.status_code != 200:
                raise ApiError(
                    f"HTTP {resp.status_code} from {url}: {resp.text[:200]}"
                )

            try:
                payload = resp.json()
            except ValueError as exc:
                raise ApiError(f"Invalid JSON from {url}: {exc}") from exc

            cache_headers = {
                name: str(resp.headers[name])
                for name in CACHE_HEADER_NAMES
                if name in resp.headers
            }
            meta = ApiResponseMeta(
                url=url,
                status_code=resp.status_code,
                downloaded_at_utc=downloaded_at,
                http_date=resp.headers.get("Date"),
                cache_headers=cache_headers,
                rate_limit_limit=limit,
                rate_limit_remaining=rem,
                rate_limit_reset=reset_raw,
            )
            return payload, meta

        raise ApiError(f"Failed calling {url}: {last_error}")

    def fetch_market_settings(self) -> Tuple[float, ApiResponseMeta]:
        """Fetch live marketplace settings and return sellTaxPercentage (e.g. 1.0 = 1%)."""
        payload, meta = self._get_json(
            MARKET_SETTINGS_ENDPOINT, "market_settings_requests"
        )
        if not isinstance(payload, dict) or "sellTaxPercentage" not in payload:
            raise ApiError(
                f"Unexpected market-settings response structure: {payload!r}"
            )
        raw_tax = payload["sellTaxPercentage"]
        if isinstance(raw_tax, bool) or not isinstance(raw_tax, (int, float)):
            raise ApiError(f"Invalid sellTaxPercentage value: {raw_tax!r}")
        tax_pct = float(raw_tax)
        if tax_pct < 0 or tax_pct >= 100 or math.isnan(tax_pct):
            raise ApiError(f"Out-of-range sellTaxPercentage: {tax_pct!r}")
        return tax_pct, meta

    def fetch_bulk_prices(self) -> Tuple[Dict[int, PriceSnapshot], ApiResponseMeta]:
        """Download the latest bulk market price snapshot once per scan."""
        payload, meta = self._get_json(
            BULK_PRICES_ENDPOINT, "bulk_price_requests"
        )
        if not isinstance(payload, list):
            raise ApiError(
                f"Unexpected bulk price response type: {type(payload).__name__}"
            )
        prices: Dict[int, PriceSnapshot] = {}
        for entry in payload:
            if not isinstance(entry, dict):
                continue
            snapshot = _parse_snapshot(entry, source="bulk")
            prices[snapshot.item_id] = snapshot
        return prices, meta

    def fetch_item_price(self, item_id: int) -> PriceSnapshot:
        """Fetch latest price for a single item missing from the bulk snapshot."""
        path = ITEM_PRICE_ENDPOINT.format(item_id=item_id)
        try:
            payload, _ = self._get_json(path, "individual_price_requests")
        except ApiError:
            self.stats["individual_price_failures"] += 1
            raise
        if not isinstance(payload, dict):
            self.stats["individual_price_failures"] += 1
            raise ApiError(
                f"Unexpected individual price response for item {item_id}: {payload!r}"
            )
        return _parse_snapshot(payload, source="individual")

    def fetch_comprehensive_price(self, item_id: int) -> OrderBook:
        """Fetch detailed order book for an item, cached within the current scan."""
        if item_id in self._comprehensive_cache:
            self.stats["comprehensive_cache_hits"] += 1
            return self._comprehensive_cache[item_id]

        path = COMPREHENSIVE_PRICE_ENDPOINT.format(item_id=item_id)
        try:
            payload, _ = self._get_json(path, "comprehensive_price_requests")
        except ApiError:
            self.stats["comprehensive_price_failures"] += 1
            raise

        if not isinstance(payload, dict):
            self.stats["comprehensive_price_failures"] += 1
            raise ApiError(
                f"Unexpected comprehensive response for item {item_id}: {payload!r}"
            )
        book = OrderBook(
            item_id=item_id,
            sells=_parse_levels(
                payload.get("lowestSellPricesWithVolume"), descending=False
            ),
            buys=_parse_levels(
                payload.get("highestBuyPricesWithVolume"), descending=True
            ),
        )
        self._comprehensive_cache[item_id] = book
        return book

    def fetch_item_metadata(self) -> Tuple[List[Dict[str, Any]], ApiResponseMeta]:
        """Download full item metadata catalogue (ONLY call on explicit --refresh-ids)."""
        payload, meta = self._get_json(
            ITEMS_METADATA_ENDPOINT, "metadata_requests"
        )
        if not isinstance(payload, list):
            raise ApiError(
                f"Unexpected metadata response type: {type(payload).__name__}"
            )
        return payload, meta

    def get_stats(self) -> Dict[str, int]:
        """Return request statistics for this scan."""
        return dict(self.stats)
