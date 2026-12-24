"""Intigriti source parser."""

from __future__ import annotations

from typing import Any

from ..models import Asset, Program
from . import canonical_asset_type, parse_bounty, slugify


def parse_program(raw: dict[str, Any]) -> Program:
    """Parse a single record from intigriti_data.json."""
    if not isinstance(raw, dict):
        raise ValueError(f"expected dict record, got {type(raw).__name__}")

    company_handle = str(raw.get("company_handle") or "").strip()
    handle = str(raw.get("handle") or "").strip()
    uid = str(raw.get("id") or "").strip()
    if not uid:
        uid = f"{company_handle}/{handle}".strip("/")
    name = str(raw.get("name") or handle or company_handle or uid).strip()
    if not uid:
        raise ValueError(f"intigriti record missing id/handle: {name!r}")

    max_bounty_raw, currency = parse_bounty(raw.get("max_bounty"), default_currency="EUR")

    targets = raw.get("targets") or {}
    in_scope = targets.get("in_scope") or [] if isinstance(targets, dict) else []
    assets: list[Asset] = []
    seen_ids: set[str] = set()
    for item in in_scope:
        if not isinstance(item, dict):
            continue
        ident = str(item.get("endpoint") or item.get("target") or "").strip()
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

    status = str(raw.get("status") or "open").strip().lower()
    conf = str(raw.get("confidentiality_level") or "public").strip().lower()
    offers_bounties = max_bounty_raw is not None and max_bounty_raw > 0

    return Program(
        platform="intigriti",
        uid=uid,
        name=name,
        url=str(raw.get("url") or "").strip(),
        org_key=slugify(company_handle or name),
        assets=assets,
        offers_bounties=offers_bounties,
        is_open=(status == "open"),
        is_public=(conf == "public"),
        is_managed=False,
        max_bounty_raw=max_bounty_raw,
        currency=currency,
    )
