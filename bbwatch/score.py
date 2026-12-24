"""Pure gated scoring model with opportunity freshness multiplier."""

from __future__ import annotations

import math

from .config import Config
from .models import Program, ProgramHistory, ScoreBreakdown

_SEVERITY_FACTOR = {
    "critical": 1.00,
    "high": 0.90,
    "medium": 0.65,
    "low": 0.35,
    "none": 0.00,
}


def _response_term(program: Program, cfg: Config) -> float:
    """Normalized responsiveness in [0, 1].

    Prefers average_time_to_first_program_response (hours) over composite
    response_efficiency_percentage when both are present.
    """
    eff = program.response_efficiency
    hours = program.avg_first_response_hours

    eff_norm: float | None = None
    if eff is not None:
        eff_norm = max(0.0, min(eff, 100.0)) / 100.0

    time_norm: float | None = None
    if hours is not None and hours > 0:
        # 6h -> ~0.95, 24h -> ~0.82, 72h -> ~0.58, 168h -> ~0.35, 336h -> ~0.18
        time_norm = math.exp(-hours / 168.0)

    if time_norm is not None and eff_norm is not None:
        return 0.65 * time_norm + 0.35 * eff_norm
    if time_norm is not None:
        return time_norm
    if eff_norm is not None:
        return 0.55 * eff_norm + 0.45 * cfg.scoring.unknown_response_score
    return cfg.scoring.unknown_response_score


def _surface_term(program: Program, cfg: Config) -> tuple[float, float]:
    """Weighted eligible attack surface and severity factor in [0, 1]."""
    eligible = program.eligible_assets
    if not eligible:
        return 0.0, 0.0

    weights = cfg.scoring.asset_weights
    total_weight = 0.0
    high_value_weight = 0.0
    for asset in eligible:
        w = weights.get(asset.asset_type, weights.get("other", 0.3))
        total_weight += w
        if asset.is_wildcard or asset.asset_type in {
            "wildcard",
            "api",
            "source_code",
            "smart_contract",
            "ai_model",
            "mobile",
        }:
            high_value_weight += w

    # Combine absolute weighted surface (saturated at 8.0) with high-value density
    # so a focused 4-asset wildcard/API program can beat a bloated 300-URL program.
    magnitude = min(total_weight / 8.0, 1.0)
    density = high_value_weight / total_weight if total_weight > 0 else 0.0
    raw_surface = 0.55 * magnitude + 0.45 * density

    max_sev = program.max_severity
    sev_factor = _SEVERITY_FACTOR.get(max_sev, 0.85) if max_sev is not None else 0.85
    return max(0.0, min(1.0, raw_surface * sev_factor)), sev_factor


def _payout_term(program: Program, cfg: Config) -> float:
    """USD bounty sweet spot in [0, 1] ($3k-$20k ideal, conservative prior if unknown)."""
    usd = program.max_bounty_usd
    if usd is None:
        return cfg.scoring.unknown_payout_score
    floor = cfg.scoring.min_bounty_usd
    if usd < floor:
        return 0.0
    if usd <= 3000.0:
        span = max(1.0, 3000.0 - floor)
        return 0.5 * ((usd - floor) / span)
    if usd <= 20000.0:
        return 0.5 + 0.5 * ((usd - 3000.0) / 17000.0)
    return 1.0


def _scope_term(program: Program) -> float:
    """Eligible scope sweet spot in [0, 1] (medium scope beats huge crowded ones)."""
    n = len(program.eligible_assets)
    if n < 3:
        return 0.0
    if n <= 35:
        return (n - 3) / 32.0
    if n <= 60:
        return 1.0
    return max(0.25, 1.0 - (n - 60) / 120.0)


def score_program(
    program: Program,
    history: ProgramHistory,
    cfg: Config,
) -> ScoreBreakdown:
    """Pure gated scorer returning quality (0-100), opportunity (0-1), and breakdown."""
    s = cfg.scoring
    eligible_count = len(program.eligible_assets)
    config_muted = cfg.filters.is_muted(program.key, program.name, program.org_key)
    max_sev = program.max_severity

    bounty_floor_ok = (
        program.max_bounty_usd >= s.min_bounty_usd
        if program.max_bounty_usd is not None
        else not s.require_known_bounty
    )
    # If currency conversion failed for a non-USD known amount, do not let it slip through.
    if program.max_bounty_raw is not None and program.max_bounty_usd is None:
        bounty_floor_ok = False

    gates = {
        "bounty_eligible": program.offers_bounties,
        "open": program.is_open,
        "public": program.is_public,
        "not_managed": (not program.is_managed) if s.exclude_managed else True,
        "not_muted": (not history.muted) and (not config_muted),
        "min_assets": eligible_count >= s.min_assets,
        "min_bounty": bounty_floor_ok,
        "severity_ok": max_sev != "none",
    }
    gate_product = 1.0 if all(gates.values()) else 0.0

    r_hat = _response_term(program, cfg)
    w_hat, sev_factor = _surface_term(program, cfg)
    p_hat = _payout_term(program, cfg)
    s_hat = _scope_term(program)

    wt = s.weights
    norm_total = wt.total()
    weighted = (
        wt.response * r_hat
        + wt.surface * w_hat
        + wt.payout * p_hat
        + wt.scope * s_hat
    ) / norm_total

    quality = 100.0 * gate_product * weighted

    o_new = max(0.0, 1.0 - max(0.0, history.age_days) / max(1.0, s.freshness_days))
    o_scope = min(1.0, len(history.added_assets) / max(1.0, s.scope_full_credit))
    o_pay = 1.0 if history.payout_raised else 0.0
    opportunity = max(o_new, o_scope, o_pay) if gate_product > 0.0 else 0.0

    opportunity_product = quality * opportunity
    boost = max(0.0, s.opportunity_digest_boost)
    effective_score = min(100.0, quality * ((1.0 - boost) + boost * opportunity))

    reasons: list[str] = []
    if gate_product == 0.0:
        failed = ", ".join(k for k, ok in gates.items() if not ok)
        reasons.append(f"gated out ({failed})")
    else:
        if history.is_new:
            reasons.append("new program")
        elif o_new > 0:
            reasons.append(f"fresh ({history.age_days:.1f}d old)")
        if history.added_assets:
            reasons.append(f"+{len(history.added_assets)} assets")
        if history.removed_assets:
            reasons.append(f"-{len(history.removed_assets)} assets")
        if history.payout_raised:
            reasons.append("payout raised")
        if program.max_bounty_usd is None:
            reasons.append("payout unknown (conservative prior)")

    return ScoreBreakdown(
        gates=gates,
        gate_product=gate_product,
        response=round(r_hat, 4),
        surface=round(w_hat, 4),
        payout=round(p_hat, 4),
        scope=round(s_hat, 4),
        severity_factor=round(sev_factor, 4),
        quality=round(quality, 1),
        o_new=round(o_new, 4),
        o_scope=round(o_scope, 4),
        o_pay=round(o_pay, 4),
        opportunity=round(opportunity, 4),
        score=round(effective_score, 1),
        opportunity_product=round(opportunity_product, 1),
        reasons=reasons,
    )
