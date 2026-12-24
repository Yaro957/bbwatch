"""FX conversion, canonical organization keys, and cross-platform deduplication."""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta

from .config import FxConfig
from .models import Program

_STRIP_SUFFIX_RE = re.compile(
    r"\b("
    r"bug\s+bounty\s+program|bug\s+bounty|vulnerability\s+disclosure\s+program|"
    r"vulnerability\s+disclosure|managed\s+bug\s+bounty|private\s+program|"
    r"public\s+program|bbp|vdp|bounty|program|inc|llc|ltd|corp|corporation|"
    r"gmbh|sarl|sas|plc|ag|bv|nv|co|group|technologies|technology|holdings"
    r")\b",
    re.IGNORECASE,
)
_MULTI_PART_TLDS = frozenset(
    {
        "co.uk",
        "org.uk",
        "ac.uk",
        "com.au",
        "net.au",
        "co.jp",
        "co.in",
        "com.br",
        "co.nz",
        "com.sg",
    }
)


def fetch_fx_rates(url: str, timeout: int = 15) -> dict[str, float]:
    """Fetch USD-based FX rates (units per 1 USD) from a JSON endpoint."""
    req = urllib.request.Request(url, headers={"User-Agent": "bbwatch/2.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    raw_rates = payload.get("rates")
    if not isinstance(raw_rates, dict) or not raw_rates:
        raise ValueError("FX response missing rates dictionary")
    rates: dict[str, float] = {"USD": 1.0}
    for code, val in raw_rates.items():
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
            rates[str(code).upper()] = float(val)
    return rates


def resolve_fx_rates(
    fx_cfg: FxConfig,
    cached_rates: dict[str, float] | None,
    cached_at: str | None,
    *,
    allow_network: bool = True,
    now: datetime | None = None,
) -> tuple[dict[str, float], bool, str | None]:
    """Return (rates, refreshed, warning_message)."""
    current_time = now or datetime.now(UTC)
    if cached_rates and cached_at:
        try:
            ts = datetime.fromisoformat(cached_at)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if current_time - ts < timedelta(hours=fx_cfg.cache_ttl_hours):
                merged = {**fx_cfg.fallback_rates, **cached_rates, "USD": 1.0}
                return merged, False, None
        except ValueError:
            pass

    if allow_network and fx_cfg.url:
        try:
            live = fetch_fx_rates(fx_cfg.url)
            merged = {**fx_cfg.fallback_rates, **live, "USD": 1.0}
            return merged, True, None
        except Exception as exc:
            warning = f"fx refresh failed ({exc}); using cached/fallback rates"
            base = {**fx_cfg.fallback_rates, **(cached_rates or {}), "USD": 1.0}
            return base, False, warning

    base = {**fx_cfg.fallback_rates, **(cached_rates or {}), "USD": 1.0}
    return base, False, None


def to_usd(amount: float | None, currency: str | None, rates: dict[str, float]) -> float | None:
    """Convert an amount in `currency` to USD using units-per-1-USD rates."""
    if amount is None:
        return None
    code = (currency or "USD").strip().upper()
    if code == "USD":
        return float(amount)
    rate = rates.get(code)
    if rate is None or rate <= 0:
        return None
    return float(amount) / rate


def registrable_domain(url_or_host: str) -> str:
    """Best-effort extraction of registrable domain for cross-platform org matching."""
    text = url_or_host.strip().lower()
    if not text:
        return ""
    if "://" not in text:
        text = "https://" + text
    host = urllib.parse.urlparse(text).hostname or ""
    host = host.strip(".").removeprefix("www.")
    if not host or "." not in host:
        return ""
    # Skip IP literals.
    if re.fullmatch(r"\d+(?:\.\d+){3}", host):
        return ""
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _MULTI_PART_TLDS:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def normalize_org_key(program: Program) -> str:
    """Compute a normalized cross-platform organization key."""
    if program.website:
        dom = registrable_domain(program.website)
        if dom:
            label = dom.split(".")[0]
            cleaned = re.sub(r"[^a-z0-9]+", "", label)
            if len(cleaned) >= 3:
                return cleaned

    # Try stripping boilerplate words from program name (e.g. "Acme Bug Bounty Program").
    name = _STRIP_SUFFIX_RE.sub(" ", program.name.lower())
    # Strip boilerplate suffixes and collapse to compact alphanumeric key.
    compact = re.sub(r"[^a-z0-9]+", "", name)
    if compact:
        return compact
    return re.sub(r"[^a-z0-9]+", "", program.org_key.lower()) or program.uid.lower()


def apply_normalization(program: Program, rates: dict[str, float]) -> Program:
    """Populate USD bounty and normalized org_key on a program in place."""
    if program.max_bounty_raw is not None:
        program.max_bounty_usd = to_usd(program.max_bounty_raw, program.currency, rates)
    else:
        program.max_bounty_usd = None
    program.org_key = normalize_org_key(program)
    return program


def dedupe_by_org(ranked: list[tuple[Program, float]]) -> list[tuple[Program, float]]:
    """Keep the highest-scoring listing per normalized org_key and annotate `also_on`."""
    best: dict[str, tuple[Program, float]] = {}
    platforms_by_org: dict[str, list[str]] = {}

    for program, metric in ranked:
        org = program.org_key or program.key
        platforms_by_org.setdefault(org, [])
        if program.platform not in platforms_by_org[org]:
            platforms_by_org[org].append(program.platform)

        current = best.get(org)
        if current is None or metric > current[1]:
            best[org] = (program, metric)

    result: list[tuple[Program, float]] = []
    for org, (program, metric) in best.items():
        others = [p for p in platforms_by_org[org] if p != program.platform]
        program.also_on = sorted(others)
        result.append((program, metric))

    result.sort(key=lambda pair: pair[1], reverse=True)
    return result
