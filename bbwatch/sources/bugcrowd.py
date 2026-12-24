"""Bugcrowd source parser."""

from __future__ import annotations

from typing import Any

from ..models import Asset, Program
from . import canonical_asset_type, parse_bounty, slug_from_url, slugify


def _iter_in_scope_targets(raw: dict[str, Any]) -> list[dict[str, Any]]:
    targets = raw.get("targets")
    if isinstance(targets, dict) and isinstance(targets.get("in_scope"), list):
        return [t for t in targets["in_scope"] if isinstance(t, dict)]

    # Fallback if upstream ever switches to Bugcrowd's target_groups layout.
    out: list[dict[str, Any]] = []
    for group in raw.get("target_groups") or []:
        if not isinstance(group, dict):
            continue
        if group.get("in_scope") is False:
            continue
        for t in group.get("targets") or []:
            if isinstance(t, dict):
                out.append(t)
    return out


def parse_program(raw: dict[str, Any]) -> Program:
    """Parse a single record from bugcrowd_data.json."""
    if not isinstance(raw, dict):
        raise ValueError(f"expected dict record, got {type(raw).__name__}")

    name = str(raw.get("name") or "").strip()
    url = str(raw.get("url") or "").strip()
    uid = slug_from_url(url) or slugify(name)
    if not name and uid == "unknown":
        raise ValueError("bugcrowd record missing name and url")

    max_bounty_raw, currency = parse_bounty(raw.get("max_payout"), default_currency="USD")
    if max_bounty_raw is None and "max_bounty" in raw:
        max_bounty_raw, currency = parse_bounty(raw.get("max_bounty"), default_currency="USD")

    assets: list[Asset] = []
    seen_ids: set[str] = set()
    for item in _iter_in_scope_targets(raw):
        ident = str(item.get("target") or item.get("uri") or item.get("name") or "").strip()
        if not ident or ident in seen_ids:
            continue
        seen_ids.add(ident)
        raw_type = item.get("type") or item.get("category")
        assets.append(
            Asset(
                identifier=ident,
                asset_type=canonical_asset_type(raw_type, ident),
                eligible=True,
                in_scope=True,
            )
        )

    offers_bounties = max_bounty_raw is not None and max_bounty_raw > 0
    return Program(
        platform="bugcrowd",
        uid=uid,
        name=name or uid,
        url=url,
        org_key=slugify(name or uid),
        assets=assets,
        offers_bounties=offers_bounties,
        is_open=True,
        is_public=True,
        is_managed=bool(raw.get("managed_by_bugcrowd")),
        max_bounty_raw=max_bounty_raw,
        currency=currency,
    )
