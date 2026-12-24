"""Configuration loader backed by stdlib tomllib."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_CONFIG_PATH = Path(__file__).with_name("config.toml")
DEFAULT_ENV_PATH = Path.home() / ".bbwatch.env"


@dataclass(frozen=True, slots=True)
class WeightsConfig:
    response: float = 0.25
    surface: float = 0.30
    payout: float = 0.25
    scope: float = 0.20

    def total(self) -> float:
        return self.response + self.surface + self.payout + self.scope


@dataclass(frozen=True, slots=True)
class ScoringConfig:
    min_score: float = 50.0
    top_n: int = 10
    scope_jump: int = 3
    min_assets: int = 3
    min_bounty_usd: float = 500.0
    require_known_bounty: bool = False
    exclude_managed: bool = False
    freshness_days: float = 14.0
    scope_full_credit: float = 5.0
    payout_raise_min_usd: float = 500.0
    payout_raise_min_pct: float = 0.10
    min_opportunity: float = 0.25
    cooldown_days: float = 7.0
    prune_days: float = 30.0
    count_drop_ratio: float = 0.5
    opportunity_digest_boost: float = 0.30
    unknown_response_score: float = 0.45
    unknown_payout_score: float = 0.35
    weights: WeightsConfig = field(default_factory=WeightsConfig)
    asset_weights: dict[str, float] = field(
        default_factory=lambda: {
            "wildcard": 1.50,
            "api": 1.30,
            "source_code": 1.30,
            "smart_contract": 1.30,
            "ai_model": 1.30,
            "mobile": 1.15,
            "executable": 1.00,
            "hardware": 1.00,
            "web": 0.75,
            "network": 0.60,
            "other": 0.30,
        }
    )


@dataclass(frozen=True, slots=True)
class FxConfig:
    url: str = "https://open.er-api.com/v6/latest/USD"
    cache_ttl_hours: float = 24.0
    fallback_rates: dict[str, float] = field(
        default_factory=lambda: {
            "USD": 1.0,
            "EUR": 0.92,
            "GBP": 0.79,
        }
    )


@dataclass(frozen=True, slots=True)
class FiltersConfig:
    mute_patterns: tuple[re.Pattern[str], ...] = ()
    allow_patterns: tuple[re.Pattern[str], ...] = ()

    def is_muted(self, key: str, name: str, org_key: str) -> bool:
        haystacks = (key, name, org_key)
        if any(p.search(h) for p in self.allow_patterns for h in haystacks):
            return False
        return any(p.search(h) for p in self.mute_patterns for h in haystacks)


@dataclass(frozen=True, slots=True)
class NotifyConfig:
    heartbeat_fallback_to_main: bool = True
    max_message_chars: int = 3800
    max_added_preview: int = 5


@dataclass(frozen=True, slots=True)
class Config:
    scoring: ScoringConfig = field(default_factory=ScoringConfig)
    fx: FxConfig = field(default_factory=FxConfig)
    filters: FiltersConfig = field(default_factory=FiltersConfig)
    notify: NotifyConfig = field(default_factory=NotifyConfig)


def _compile_patterns(raw: Any) -> tuple[re.Pattern[str], ...]:
    if not raw:
        return ()
    return tuple(re.compile(str(item), re.IGNORECASE) for item in raw)


def load_config(path: Path | None = None) -> Config:
    """Load configuration from a TOML file (defaults to bundled config.toml)."""
    cfg_path = path or DEFAULT_CONFIG_PATH
    with cfg_path.open("rb") as fh:
        raw = tomllib.load(fh)

    s_raw = raw.get("scoring", {})
    w_raw = s_raw.get("weights", {})
    weights = WeightsConfig(
        response=float(w_raw.get("response", 0.25)),
        surface=float(w_raw.get("surface", 0.30)),
        payout=float(w_raw.get("payout", 0.25)),
        scope=float(w_raw.get("scope", 0.20)),
    )
    if weights.total() <= 0:
        raise ValueError("scoring.weights must sum to a positive number")

    default_scoring = ScoringConfig()
    aw_raw = s_raw.get("asset_weights") or default_scoring.asset_weights
    scoring = ScoringConfig(
        min_score=float(s_raw.get("min_score", 50.0)),
        top_n=int(s_raw.get("top_n", 10)),
        scope_jump=int(s_raw.get("scope_jump", 3)),
        min_assets=int(s_raw.get("min_assets", 3)),
        min_bounty_usd=float(s_raw.get("min_bounty_usd", 500.0)),
        require_known_bounty=bool(s_raw.get("require_known_bounty", False)),
        exclude_managed=bool(s_raw.get("exclude_managed", False)),
        freshness_days=float(s_raw.get("freshness_days", 14.0)),
        scope_full_credit=float(s_raw.get("scope_full_credit", 5.0)),
        payout_raise_min_usd=float(s_raw.get("payout_raise_min_usd", 500.0)),
        payout_raise_min_pct=float(s_raw.get("payout_raise_min_pct", 0.10)),
        min_opportunity=float(s_raw.get("min_opportunity", 0.25)),
        cooldown_days=float(s_raw.get("cooldown_days", 7.0)),
        prune_days=float(s_raw.get("prune_days", 30.0)),
        count_drop_ratio=float(s_raw.get("count_drop_ratio", 0.5)),
        opportunity_digest_boost=float(s_raw.get("opportunity_digest_boost", 0.30)),
        unknown_response_score=float(s_raw.get("unknown_response_score", 0.45)),
        unknown_payout_score=float(s_raw.get("unknown_payout_score", 0.35)),
        weights=weights,
        asset_weights={str(k).lower(): float(v) for k, v in aw_raw.items()},
    )

    fx_raw = raw.get("fx", {})
    fb_raw = fx_raw.get("fallback_rates") or {"USD": 1.0, "EUR": 0.92, "GBP": 0.79}
    fx = FxConfig(
        url=str(fx_raw.get("url", "https://open.er-api.com/v6/latest/USD")),
        cache_ttl_hours=float(fx_raw.get("cache_ttl_hours", 24.0)),
        fallback_rates={str(k).upper(): float(v) for k, v in fb_raw.items()},
    )

    f_raw = raw.get("filters", {})
    filters = FiltersConfig(
        mute_patterns=_compile_patterns(f_raw.get("mute_patterns")),
        allow_patterns=_compile_patterns(f_raw.get("allow_patterns")),
    )

    n_raw = raw.get("notify", {})
    notify = NotifyConfig(
        heartbeat_fallback_to_main=bool(n_raw.get("heartbeat_fallback_to_main", True)),
        max_message_chars=int(n_raw.get("max_message_chars", 3800)),
        max_added_preview=int(n_raw.get("max_added_preview", 5)),
    )

    return Config(scoring=scoring, fx=fx, filters=filters, notify=notify)


def load_secrets(env_path: Path | None = None) -> dict[str, str]:
    """Read secrets from os.environ; read ~/.bbwatch.env only outside CI."""
    secrets: dict[str, str] = {}
    is_ci = os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"}
    path = env_path if env_path is not None else DEFAULT_ENV_PATH
    if not is_ci and path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            secrets[k.strip()] = v.strip().strip('"').strip("'")

    # Process environment always takes precedence over file.
    for key in ("BOT_TOKEN", "CHAT_ID", "HEARTBEAT_CHAT_ID", "BBWATCH_DB"):
        val = os.environ.get(key)
        if val:
            secrets[key] = val.strip()
    return secrets
