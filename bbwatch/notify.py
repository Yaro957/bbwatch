"""Telegram HTML notification formatting, chunking, and retry/429 handling."""

from __future__ import annotations

import html
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from .models import AlertEvent, Program, ProgramHistory, ScoreBreakdown

TELEGRAM_API_BASE = "https://api.telegram.org/bot{token}/sendMessage"


class NotifyError(RuntimeError):
    """Raised when Telegram delivery fails (never embeds BOT_TOKEN)."""


def chunk_html_blocks(blocks: list[str], max_chars: int = 3800) -> list[str]:
    """Pack paragraphs separated by blank lines without cutting mid-record."""
    limit = max(200, max_chars)
    chunks: list[str] = []
    current = ""

    for raw_block in blocks:
        block = raw_block.strip()
        if not block:
            continue
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue

        if current:
            chunks.append(current)
            current = ""

        if len(block) <= limit:
            current = block
            continue

        # Single oversized block: split on lines first, then hard-split if needed.
        line_buf = ""
        for line in block.splitlines():
            line_cand = f"{line_buf}\n{line}" if line_buf else line
            if len(line_cand) <= limit:
                line_buf = line_cand
            else:
                if line_buf:
                    chunks.append(line_buf)
                while len(line) > limit:
                    chunks.append(line[:limit])
                    line = line[limit:]
                line_buf = line
        current = line_buf

    if current:
        chunks.append(current)
    return chunks


def _format_bounty(program: Program) -> str:
    if program.max_bounty_usd is not None:
        base = f"${program.max_bounty_usd:,.0f}"
        curr = (program.currency or "USD").upper()
        if curr != "USD" and program.max_bounty_raw is not None:
            return f"{base} ({program.max_bounty_raw:,.0f} {curr})"
        return base
    if program.max_bounty_raw is not None:
        curr = (program.currency or "?").upper()
        return f"{program.max_bounty_raw:,.0f} {curr}"
    return "?"


def _format_response(program: Program) -> str:
    parts: list[str] = []
    if program.avg_first_response_hours is not None:
        parts.append(f"{program.avg_first_response_hours:.0f}h")
    if program.response_efficiency is not None:
        parts.append(f"{program.response_efficiency:.0f}%")
    return " / ".join(parts) if parts else "?"


def _format_title_link(program: Program) -> str:
    name = html.escape(program.name)
    if program.url and program.url.startswith(("https://", "http://")):
        href = html.escape(program.url, quote=True)
        return f'<a href="{href}">{name}</a>'
    return name


def format_program_html(program: Program, breakdown: ScoreBreakdown) -> str:
    """Render a compact HTML card for a scored program."""
    header = (
        f"<b>[{breakdown.score:.1f}]</b> {_format_title_link(program)} "
        f"({html.escape(program.platform)})"
    )
    if program.also_on:
        others = html.escape(", ".join(program.also_on))
        header += f" <i>[also: {others}]</i>"

    bounty = html.escape(_format_bounty(program))
    resp = html.escape(_format_response(program))
    eligible_n = len(program.eligible_assets)
    wild_n = program.wildcard_count
    meta = (
        f"  q={breakdown.quality:.1f} opp={breakdown.opportunity:.2f} | "
        f"max={bounty} | resp={resp} | scope={eligible_n} ({wild_n}*)"
    )
    if program.max_severity:
        meta += f" | sev={html.escape(program.max_severity)}"
    return f"{header}\n{meta}\n  <code>{html.escape(program.key)}</code>"


def format_alert_html(event: AlertEvent, max_added_preview: int = 5) -> str:
    """Render a single alert event block in Telegram HTML."""
    lines = [
        f"<b>{html.escape(event.kind)}</b> — {html.escape(event.detail)}",
        format_program_html(event.program, event.breakdown),
    ]
    if event.added_assets:
        preview = list(event.added_assets[:max_added_preview])
        extra = len(event.added_assets) - len(preview)
        shown = ", ".join(html.escape(a) for a in preview)
        suffix = f" (+{extra} more)" if extra > 0 else ""
        lines.append(f"  + {shown}{suffix}")
    elif event.removed_assets:
        preview = list(event.removed_assets[:max_added_preview])
        extra = len(event.removed_assets) - len(preview)
        shown = ", ".join(html.escape(a) for a in preview)
        suffix = f" (+{extra} more)" if extra > 0 else ""
        lines.append(f"  - {shown}{suffix}")
    return "\n".join(lines)


def format_digest_blocks(
    items: list[tuple[Program, ScoreBreakdown]],
    top_n: int,
) -> list[str]:
    """Build HTML blocks for the top-N digest."""
    blocks = [f"<b>Top {min(top_n, len(items))} programs (gated quality + freshness)</b>"]
    for program, breakdown in items[:top_n]:
        blocks.append(format_program_html(program, breakdown))
    return blocks


def format_heartbeat(
    platform_status: dict[str, str],
    scored_count: int,
    alert_count: int,
    duration_s: float,
    error_count: int,
) -> str:
    """Single-line liveness summary sent at the end of every run."""
    counts = " ".join(f"{k}={v}" for k, v in platform_status.items())
    err_part = f" | errors {error_count}" if error_count else ""
    return (
        f"fetched {counts} | scored {scored_count} | alerts {alert_count}"
        f"{err_part} | {duration_s:.1f}s"
    )


def format_explain(
    program: Program,
    history: ProgramHistory,
    breakdown: ScoreBreakdown,
) -> str:
    """Plain-text per-term scoring breakdown for `bbwatch explain <key>`."""
    lines = [
        f"Key:      {program.key}",
        f"Name:     {program.name}",
        f"Org key:  {program.org_key}",
        f"URL:      {program.url or '-'}",
        f"Bounty:   {_format_bounty(program)} (offers_bounties={program.offers_bounties})",
        f"Response: {_format_response(program)}",
        f"Scope:    {len(program.eligible_assets)} eligible / {len(program.assets)} total "
        f"({program.wildcard_count} wildcard, max_sev={program.max_severity or '?'})",
        "",
        "Gates:",
    ]
    for name, passed in breakdown.gates.items():
        mark = "PASS" if passed else "FAIL"
        lines.append(f"  [{mark}] {name}")

    lines.extend(
        [
            "",
            "Terms (0-1):",
            f"  response:        {breakdown.response:.3f}",
            f"  surface:         {breakdown.surface:.3f} "
            f"(severity_factor={breakdown.severity_factor:.2f})",
            f"  payout:          {breakdown.payout:.3f}",
            f"  scope:           {breakdown.scope:.3f}",
            "",
            "Opportunity (0-1):",
            f"  o_new:           {breakdown.o_new:.3f} "
            f"(is_new={history.is_new}, age={history.age_days:.1f}d)",
            f"  o_scope:         {breakdown.o_scope:.3f} "
            f"(+{len(history.added_assets)} / -{len(history.removed_assets)})",
            f"  o_pay:           {breakdown.o_pay:.3f} (raised={history.payout_raised})",
            f"  opportunity:     {breakdown.opportunity:.3f}",
            "",
            f"Quality:           {breakdown.quality:.1f} / 100",
            f"Q * O:             {breakdown.opportunity_product:.1f} / 100",
            f"Digest score:      {breakdown.score:.1f} / 100",
        ]
    )
    if breakdown.reasons:
        lines.append(f"Notes:             {'; '.join(breakdown.reasons)}")
    if history.last_notified_at:
        lines.append(f"Last notified:     {history.last_notified_at}")
    if history.muted:
        lines.append("Muted:             True (in DB)")
    return "\n".join(lines)


def send_telegram(
    token: str | None,
    chat_id: str | None,
    blocks: list[str],
    *,
    max_chars: int = 3800,
    dry_run: bool = False,
    parse_mode: str = "HTML",
    retries: int = 3,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    """Send chunked Telegram messages with 429 retry_after handling.

    Prints to stdout when `dry_run` is True or credentials are absent.
    Returns the number of chunks sent/printed.
    """
    chunks = chunk_html_blocks(blocks, max_chars=max_chars)
    if not chunks:
        return 0

    if dry_run or not token or not chat_id:
        for idx, chunk in enumerate(chunks):
            if idx:
                print("\n--- chunk ---\n")
            print(chunk)
        return len(chunks)

    endpoint = TELEGRAM_API_BASE.format(token=token)
    for chunk in chunks:
        payload: dict[str, str] = {
            "chat_id": chat_id,
            "text": chunk,
            "disable_web_page_preview": "true",
        }
        if parse_mode:
            payload["parse_mode"] = parse_mode
        data = urllib.parse.urlencode(payload).encode("utf-8")

        for attempt in range(retries):
            req = urllib.request.Request(endpoint, data=data, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    resp.read()
                break
            except urllib.error.HTTPError as exc:
                raw_body = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 and attempt < retries - 1:
                    retry_after = 5.0
                    try:
                        parsed = json.loads(raw_body)
                        val = parsed.get("parameters", {}).get("retry_after")
                        if isinstance(val, (int, float)) and val > 0:
                            retry_after = float(val) + 1.0
                    except json.JSONDecodeError:
                        pass
                    sleep_fn(retry_after)
                    continue
                if 500 <= exc.code < 600 and attempt < retries - 1:
                    sleep_fn(3.0 * (attempt + 1))
                    continue
                raise NotifyError(f"Telegram HTTP {exc.code}: {raw_body[:300]}") from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if attempt < retries - 1:
                    sleep_fn(3.0 * (attempt + 1))
                    continue
                detail = exc.reason if hasattr(exc, "reason") else exc
                raise NotifyError(f"Telegram network error: {detail}") from None
    return len(chunks)
