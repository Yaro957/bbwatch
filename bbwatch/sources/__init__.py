"""Source registry and conditional HTTP fetcher for arkadiyt/bounty-targets-data."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..models import Program

BASE_URL = "https://raw.githubusercontent.com/arkadiyt/bounty-targets-data/main/data/"
USER_AGENT = "bbwatch/2.0 (+https://github.com/Yaro957/bbwatch)"


class FeedError(RuntimeError):
    """Base error for upstream feed fetch or validation problems."""


class FeedNotFoundError(FeedError):
    """Raised on HTTP 404/410 (feed moved or deleted) — never retried."""


class SchemaError(FeedError):
    """Raised when an upstream payload fails structural validation."""


@dataclass(frozen=True, slots=True)
class FetchResult:
    """Result of fetching an upstream JSON feed with conditional headers."""

    status: int
    data: list[dict[str, Any]] | None
    etag: str | None = None
    last_modified: str | None = None


@dataclass(frozen=True, slots=True)
class SourceSpec:
    """Metadata and parser binding for a single bug bounty platform."""

    platform: str
    short: str
    filename: str
    parser: Callable[[dict[str, Any]], Program]

    @property
    def url(self) -> str:
        return BASE_URL + self.filename


def parse_float(value: Any) -> float | None:
    """Convert numeric values safely, rejecting booleans and dicts."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        cleaned = value.strip().replace(",", "")
        if not cleaned:
            return None
        try:
            return float(cleaned)
        except ValueError:
            return None
    return None


def parse_bounty(raw: Any, default_currency: str = "USD") -> tuple[float | None, str | None]:
    """Parse scalar or dict bounty representations without silently returning 0.

    Raises ValueError on unexpected dict/container shapes so schema drift surfaces
    in run errors instead of making a whole platform vanish.
    """
    if raw is None:
        return None, None
    if isinstance(raw, bool):
        raise ValueError(f"unexpected bool bounty value: {raw!r}")
    if isinstance(raw, dict):
        if "value" in raw:
            val_raw = raw.get("value")
        elif "amount" in raw:
            val_raw = raw.get("amount")
        elif "max" in raw:
            val_raw = raw.get("max")
        else:
            raise ValueError(f"unexpected bounty dict keys: {sorted(raw.keys())}")
        currency = str(raw.get("currency") or default_currency).strip().upper()
        if val_raw is None:
            return None, currency
        parsed = parse_float(val_raw)
        if parsed is None:
            raise ValueError(f"unparseable bounty value in dict: {val_raw!r}")
        return parsed, currency

    parsed = parse_float(raw)
    if parsed is None:
        raise ValueError(f"unparseable bounty value: {raw!r}")
    return parsed, default_currency.strip().upper()


def slug_from_url(url: str) -> str:
    """Extract a stable slug from the last non-empty URL path segment."""
    if not url:
        return ""
    parsed = urllib.parse.urlparse(url)
    parts = [seg for seg in parsed.path.split("/") if seg]
    if parts and parts[-1].lower() in {"detail", "details", "scope", "brief"} and len(parts) > 1:
        parts = parts[:-1]
    return parts[-1] if parts else ""


def slugify(text: str) -> str:
    """Produce a stable lowercase identifier slug from arbitrary text."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "unknown"


def canonical_asset_type(raw_type: Any, identifier: str) -> str:
    """Map platform-specific asset types into canonical scoring categories."""
    t = str(raw_type or "").strip().lower().replace("-", "_")
    if t == "wildcard" or "*" in identifier:
        return "wildcard"
    if t in {"api"}:
        return "api"
    if t in {"source_code", "sourcecode", "code"}:
        return "source_code"
    if t in {"smart_contract", "smartcontract"}:
        return "smart_contract"
    if t in {"ai_model", "ai"}:
        return "ai_model"
    if t in {
        "ios",
        "android",
        "apple_store_app_id",
        "google_play_app_id",
        "windows_app_store_app_id",
        "other_apk",
        "other_ipa",
        "testflight",
        "mobile_application",
        "mobile_application_android",
        "mobile_application_ios",
    }:
        return "mobile"
    if t in {"downloadable_executables", "executable", "binary"}:
        return "executable"
    if t in {"hardware", "iot", "device"}:
        return "hardware"
    if t in {"url", "website", "web_application", "application"}:
        return "web"
    if t in {"cidr", "ip_address", "iprange", "ip_range", "network"}:
        return "network"
    return "other"


def fetch_feed(
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    retries: int = 3,
    timeout: int = 60,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> FetchResult:
    """Fetch a JSON list feed with conditional GET and distinct error classes."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    for attempt in range(retries):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read()
                try:
                    parsed = json.loads(body.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise SchemaError(f"invalid JSON from {url}: {exc}") from exc
                if not isinstance(parsed, list):
                    raise SchemaError(f"expected JSON list from {url}, got {type(parsed).__name__}")
                if parsed and not isinstance(parsed[0], dict):
                    raise SchemaError(
                        f"expected list of objects from {url}, got {type(parsed[0]).__name__}"
                    )
                return FetchResult(
                    status=int(getattr(resp, "status", 200)),
                    data=parsed,
                    etag=resp.headers.get("ETag"),
                    last_modified=resp.headers.get("Last-Modified"),
                )
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return FetchResult(
                    status=304,
                    data=None,
                    etag=exc.headers.get("ETag") or etag,
                    last_modified=exc.headers.get("Last-Modified") or last_modified,
                )
            if exc.code in (404, 410):
                raise FeedNotFoundError(
                    f"HTTP {exc.code} for {url} (feed moved or removed)"
                ) from exc
            if exc.code == 429 and attempt < retries - 1:
                retry_after = parse_float(exc.headers.get("Retry-After"))
                sleep_fn(max(1.0, (retry_after or 5.0 * (attempt + 1))))
                continue
            if 500 <= exc.code < 600 and attempt < retries - 1:
                sleep_fn(5.0 * (attempt + 1))
                continue
            raise FeedError(f"HTTP {exc.code} fetching {url}: {exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt < retries - 1:
                sleep_fn(5.0 * (attempt + 1))
                continue
            raise FeedError(f"network error fetching {url}: {exc}") from exc

    raise FeedError(f"exhausted retries fetching {url}")


def get_sources() -> tuple[SourceSpec, ...]:
    """Return all registered platform sources."""
    from . import bugcrowd, hackerone, intigriti, yeswehack

    return (
        SourceSpec("hackerone", "h1", "hackerone_data.json", hackerone.parse_program),
        SourceSpec("bugcrowd", "bc", "bugcrowd_data.json", bugcrowd.parse_program),
        SourceSpec("intigriti", "ig", "intigriti_data.json", intigriti.parse_program),
        SourceSpec("yeswehack", "ywh", "yeswehack_data.json", yeswehack.parse_program),
    )
