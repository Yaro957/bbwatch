"""YesWeHack source parser."""

from __future__ import annotations

from typing import Any

from ..models import Asset, Program
from . import canonical_asset_type, parse_bounty, slugify


def parse_program(raw: dict[str, Any]) -> Program:
    """Parse a single record from yeswehack_data.json.

    Handles both scalar EUR payouts and nested `{value, currency}` dicts so
    upstream schema changes surface cleanly instead of dropping the platform.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"expected dict record, got {type(raw).__name__}")

    uid = str(raw.get("id") or raw.get("slug") or "").strip()
    name = str(raw.get("name") or uid).strip()
    if not uid:
        raise ValueError(f"yeswehack record missing id/slug: {name!r}")

    default_curr = str(raw.get("currency") or "EUR").strip().upper()
    max_bounty_raw, currency = parse_bounty(raw.get("max_bounty"), default_currency=default_curr)

    targets = raw.get("targets") or {}
    in_scope = targets.get("in_scope") or [] if isinstance(targets, dict) else []
    assets: list[Asset] = []
    seen_ids: set[str] = set()
    for item in in_scope:
        if not isinstance(item, dict):
            continue
        ident = str(item.get("target") or item.get("endpoint") or "").strip()
        if not ident or ident in seen_ids:
            continue
        seen_ids.add(ident)
        assets.append(
            Asset(
                identifier=ident,
                asset_type=canonical_asset_type(item.get("type"), ident),
                eligible=True,
                in_scope=True,
            )
        )

    is_vdp = bool(raw.get("vdp"))
    offers_bounties = max_bounty_raw is not None and max_bounty_raw > 0 and not is_vdp
    url = str(raw.get("url") or f"https://yeswehack.com/programs/{uid}").strip()
    is_public = True if raw.get("public") is None else bool(raw.get("public"))

    return Program(
        platform="yeswehack",
        uid=uid,
        name=name,
        url=url,
        org_key=slugify(name),
        assets=assets,
        offers_bounties=offers_bounties,
        is_open=not bool(raw.get("disabled")),
        is_public=is_public,
        is_managed=bool(raw.get("managed")),
        max_bounty_raw=max_bounty_raw,
        currency=currency,
    )
