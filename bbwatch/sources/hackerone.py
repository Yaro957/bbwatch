"""HackerOne source parser."""

from __future__ import annotations

from typing import Any

from ..models import Asset, Program
from . import canonical_asset_type, parse_float, slugify


def parse_program(raw: dict[str, Any]) -> Program:
    """Parse a single record from hackerone_data.json.

    Uses `handle` as the stable uid because arkadiyt sets `id` to 0 for all rows.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"expected dict record, got {type(raw).__name__}")

    handle = str(raw.get("handle") or "").strip()
    name = str(raw.get("name") or handle or "").strip()
    if not handle:
        raise ValueError(f"hackerone record missing handle: {name!r}")

    targets = raw.get("targets") or {}
    in_scope = targets.get("in_scope") or [] if isinstance(targets, dict) else []
    assets: list[Asset] = []
    seen_ids: set[str] = set()
    for item in in_scope:
        if not isinstance(item, dict):
            continue
        if item.get("eligible_for_submission") is False:
            continue
        ident = str(item.get("asset_identifier") or "").strip()
        if not ident or ident in seen_ids:
            continue
        seen_ids.add(ident)
        sev = item.get("max_severity")
        assets.append(
            Asset(
                identifier=ident,
                asset_type=canonical_asset_type(item.get("asset_type"), ident),
                eligible=bool(item.get("eligible_for_bounty", True)),
                in_scope=True,
                max_severity=str(sev).strip().lower() if sev else None,
            )
        )

    submission_state = raw.get("submission_state")
    is_open = submission_state in (None, "open")
    avg_first = parse_float(raw.get("average_time_to_first_program_response"))
    # H1 exports 0.0 for missing/sub-hour responses even on lower-efficiency programs;
    # treat 0.0 as unknown so we do not fabricate instant-response scores.
    avg_first_hours = avg_first if (avg_first is not None and avg_first > 0) else None

    return Program(
        platform="hackerone",
        uid=handle,
        name=name or handle,
        url=str(raw.get("url") or f"https://hackerone.com/{handle}").strip(),
        org_key=slugify(name or handle),
        assets=assets,
        offers_bounties=bool(raw.get("offers_bounties")),
        is_open=is_open,
        is_public=True,
        is_managed=bool(raw.get("managed_program")),
        max_bounty_raw=None,
        currency=None,
        response_efficiency=parse_float(raw.get("response_efficiency_percentage")),
        avg_first_response_hours=avg_first_hours,
        website=str(raw.get("website") or "").strip(),
    )
