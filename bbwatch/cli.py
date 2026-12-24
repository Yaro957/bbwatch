"""Command-line interface for bbwatch."""

from __future__ import annotations

import argparse
import html
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from .config import Config, load_config, load_secrets
from .learn import MIN_TRAINING_SAMPLES, fit_and_compare
from .models import AlertEvent, Program, ScoreBreakdown
from .normalize import apply_normalization, dedupe_by_org, resolve_fx_rates
from .notify import (
    format_alert_html,
    format_digest_blocks,
    format_explain,
    format_heartbeat,
    send_telegram,
)
from .score import score_program
from .sources import FeedError, FeedNotFoundError, SchemaError, fetch_feed, get_sources
from .store import Store, utcnow_iso

DEFAULT_DB_PATH = Path.home() / ".bbwatch_state.db"
VALID_VERDICTS = ("worked", "found", "ignored", "mute", "unmute")
_KNOWN_COMMANDS = frozenset({"run", "digest", "mark", "explain", "stats", "train", "notify-error"})


def _normalize_argv(argv: list[str]) -> list[str]:
    """Keep legacy invocations (`bbwatch.py`, `bbwatch.py --digest`) working."""
    if not argv:
        return ["run"]
    first = argv[0]
    if first in _KNOWN_COMMANDS or first in {"-h", "--help"}:
        return argv
    if first == "--digest":
        return ["digest", *argv[1:]]
    return ["run", *argv]


def _resolve_db_path(explicit: str | None, secrets: dict[str, str]) -> Path:
    if explicit:
        return Path(explicit)
    env_db = secrets.get("BBWATCH_DB")
    if env_db:
        return Path(env_db)
    return DEFAULT_DB_PATH


def _open_store(db_path: Path, *, dry_run: bool) -> Store:
    if dry_run and not db_path.exists():
        return Store(Path(":memory:"))
    return Store(db_path)


def _send_or_print_error(
    secrets: dict[str, str],
    cfg: Config,
    message: str,
    *,
    dry_run: bool,
) -> None:
    chat = secrets.get("HEARTBEAT_CHAT_ID") or (
        secrets.get("CHAT_ID") if cfg.notify.heartbeat_fallback_to_main else None
    )
    send_telegram(
        secrets.get("BOT_TOKEN"),
        chat,
        [f"<b>bbwatch alert</b>\n{html.escape(message)}"],
        max_chars=cfg.notify.max_message_chars,
        dry_run=dry_run,
    )


def _execute_run(
    *,
    cfg: Config,
    secrets: dict[str, str],
    db_path: Path,
    dry_run: bool,
    send_digest: bool,
    top_n_override: int | None,
    use_cache: bool,
) -> int:
    start_mono = time.monotonic()
    started_dt = datetime.now(UTC)
    started_iso = utcnow_iso(started_dt)
    top_n = top_n_override if top_n_override is not None else cfg.scoring.top_n

    # Copy existing DB to in-memory or simply skip writes on dry-run.
    store = _open_store(db_path, dry_run=dry_run)
    try:
        baseline = store.is_baseline()
        cached_fx, cached_fx_at = store.load_fx_cache()
        rates, fx_refreshed, fx_warning = resolve_fx_rates(
            cfg.fx, cached_fx, cached_fx_at, allow_network=True, now=started_dt
        )
        errors: list[str] = []
        if fx_warning:
            errors.append(fx_warning)
        if fx_refreshed and not dry_run:
            store.save_fx_cache(rates, now=started_dt)

        platform_status: dict[str, str] = {}
        anomaly_messages: list[str] = []
        scored_items: list[tuple[Program, ScoreBreakdown]] = []
        alerts: list[AlertEvent] = []
        sources_ok = 0

        for spec in get_sources():
            cache_entry = store.get_http_cache(spec.url)
            allow_cond = use_cache and not baseline and not send_digest
            etag = cache_entry.etag if (allow_cond and cache_entry) else None
            last_mod = cache_entry.last_modified if (allow_cond and cache_entry) else None

            try:
                fetched = fetch_feed(spec.url, etag=etag, last_modified=last_mod)
            except FeedNotFoundError as exc:
                msg = f"{spec.platform}: {exc}"
                errors.append(msg)
                anomaly_messages.append(msg)
                platform_status[spec.short] = "ERR(404)"
                if not dry_run:
                    store.touch_platform(spec.platform, now=started_dt)
                continue
            except (SchemaError, FeedError) as exc:
                msg = f"{spec.platform}: {exc}"
                errors.append(msg)
                anomaly_messages.append(msg)
                platform_status[spec.short] = "ERR"
                if not dry_run:
                    store.touch_platform(spec.platform, now=started_dt)
                continue

            sources_ok += 1
            if fetched.status == 304:
                prev_cnt = cache_entry.last_count if cache_entry else None
                cnt_label = str(prev_cnt) if prev_cnt is not None else "?"
                platform_status[spec.short] = f"304({cnt_label})"
                if not dry_run:
                    store.touch_platform(spec.platform, now=started_dt)
                continue

            raw_records = fetched.data or []
            raw_count = len(raw_records)
            if (
                cache_entry is not None
                and cache_entry.last_count is not None
                and cache_entry.last_count >= 10
                and raw_count < cache_entry.last_count * cfg.scoring.count_drop_ratio
            ):
                drop_pct = (1.0 - raw_count / cache_entry.last_count) * 100.0
                msg = (
                    f"{spec.platform} shrank {drop_pct:.0f}% "
                    f"({cache_entry.last_count} -> {raw_count}); skipping sync"
                )
                errors.append(msg)
                anomaly_messages.append(msg)
                platform_status[spec.short] = f"DROP({raw_count})"
                if not dry_run:
                    store.touch_platform(spec.platform, now=started_dt)
                continue

            parse_errors = 0
            first_parse_err = ""
            for record in raw_records:
                try:
                    program = spec.parser(record)
                    apply_normalization(program, rates)
                except Exception as exc:
                    parse_errors += 1
                    if not first_parse_err:
                        first_parse_err = str(exc)
                    continue

                history = store.compute_history(
                    program,
                    now=started_dt,
                    payout_raise_min_usd=cfg.scoring.payout_raise_min_usd,
                    payout_raise_min_pct=cfg.scoring.payout_raise_min_pct,
                )
                breakdown = score_program(program, history, cfg)
                scored_items.append((program, breakdown))

                event: AlertEvent | None = None
                in_cd = store.in_cooldown(
                    history.last_notified_at, cfg.scoring.cooldown_days, now=started_dt
                )
                if (
                    not baseline
                    and not in_cd
                    and breakdown.passed_gates
                    and breakdown.quality >= cfg.scoring.min_score
                ):
                    if history.is_new and breakdown.opportunity >= cfg.scoring.min_opportunity:
                        event = AlertEvent(
                            kind="NEW",
                            program=program,
                            breakdown=breakdown,
                            detail="new qualifying program",
                        )
                    elif (
                        len(history.added_assets) >= cfg.scoring.scope_jump
                        and breakdown.opportunity >= cfg.scoring.min_opportunity
                    ):
                        event = AlertEvent(
                            kind=f"SCOPE +{len(history.added_assets)}",
                            program=program,
                            breakdown=breakdown,
                            detail="new eligible assets added",
                            added_assets=history.added_assets,
                        )
                    elif history.payout_raised:
                        prev = history.prev_max_bounty_usd
                        curr = program.max_bounty_usd
                        detail = (
                            f"payout ${prev:,.0f} -> ${curr:,.0f}"
                            if prev is not None and curr is not None
                            else "payout raised"
                        )
                        event = AlertEvent(
                            kind="PAYOUT UP",
                            program=program,
                            breakdown=breakdown,
                            detail=detail,
                        )
                    elif history.removed_assets and not history.added_assets:
                        event = AlertEvent(
                            kind="SCOPE SHRUNK",
                            program=program,
                            breakdown=breakdown,
                            detail=f"{len(history.removed_assets)} eligible assets removed",
                            removed_assets=history.removed_assets,
                        )

                if event is not None:
                    alerts.append(event)

                if not dry_run:
                    store.upsert_program(
                        program,
                        breakdown,
                        now=started_dt,
                        mark_notified=(event is not None),
                    )

            if parse_errors:
                msg = (
                    f"{spec.platform}: {parse_errors}/{raw_count} malformed records "
                    f"(first: {first_parse_err})"
                )
                errors.append(msg)
                if raw_count > 0 and parse_errors >= max(1, raw_count // 2):
                    anomaly_messages.append(msg)
            platform_status[spec.short] = str(raw_count)

            if not dry_run:
                store.save_http_cache(
                    spec.url,
                    etag=fetched.etag,
                    last_modified=fetched.last_modified,
                    last_count=raw_count,
                    now=started_dt,
                )

        if not dry_run:
            store.commit()
            if sources_ok > 0:
                store.prune_stale(cfg.scoring.prune_days, now=started_dt)
                store.mark_baseline_done()

        passing = [(p, b) for p, b in scored_items if b.passed_gates]
        token = secrets.get("BOT_TOKEN")
        chat = secrets.get("CHAT_ID")

        if anomaly_messages:
            anomaly_blocks = [
                "<b>bbwatch source warning</b>\n" + html.escape(m) for m in anomaly_messages
            ]
            send_telegram(
                token,
                chat,
                anomaly_blocks,
                max_chars=cfg.notify.max_message_chars,
                dry_run=dry_run,
            )

        if send_digest or baseline:
            score_by_key = {p.key: b for p, b in passing}
            deduped = dedupe_by_org([(p, b.score) for p, b in passing])
            ranked_pairs = [(p, score_by_key[p.key]) for p, _ in deduped]
            if ranked_pairs:
                send_telegram(
                    token,
                    chat,
                    format_digest_blocks(ranked_pairs, top_n),
                    max_chars=cfg.notify.max_message_chars,
                    dry_run=dry_run,
                )

        if alerts:
            alerts.sort(key=lambda e: e.breakdown.opportunity_product, reverse=True)
            alert_blocks = [
                format_alert_html(e, max_added_preview=cfg.notify.max_added_preview)
                for e in alerts
            ]
            send_telegram(
                token,
                chat,
                alert_blocks,
                max_chars=cfg.notify.max_message_chars,
                dry_run=dry_run,
            )

        duration_s = time.monotonic() - start_mono
        status = "ok" if sources_ok > 0 else "failed"
        heartbeat = format_heartbeat(
            platform_status,
            scored_count=len(passing),
            alert_count=len(alerts),
            duration_s=duration_s,
            error_count=len(errors),
        )

        if not dry_run:
            store.record_run(
                started=started_iso,
                finished=utcnow_iso(),
                duration_s=duration_s,
                counts=platform_status,
                errors=errors,
                alerted=len(alerts),
                status=status,
            )

        hb_chat = secrets.get("HEARTBEAT_CHAT_ID") or (
            chat if cfg.notify.heartbeat_fallback_to_main else None
        )
        send_telegram(
            token,
            hb_chat,
            [html.escape(heartbeat)],
            max_chars=cfg.notify.max_message_chars,
            dry_run=dry_run,
        )

        if errors:
            for err in errors:
                print(f"WARN: {err}", file=sys.stderr)

        return 0 if sources_ok > 0 else 1
    finally:
        store.close()


def _execute_explain(
    key: str,
    *,
    cfg: Config,
    db_path: Path,
) -> int:
    if ":" not in key:
        print(f"error: expected key like 'hackerone:handle', got {key!r}", file=sys.stderr)
        return 2
    platform, uid = key.split(":", 1)
    platform = platform.strip().lower()
    uid = uid.strip()

    spec = next((s for s in get_sources() if s.platform == platform), None)
    if spec is None:
        print(f"error: unknown platform {platform!r}", file=sys.stderr)
        return 2

    store = _open_store(db_path, dry_run=True)
    try:
        cached_fx, cached_fx_at = store.load_fx_cache()
        rates, _, _ = resolve_fx_rates(cfg.fx, cached_fx, cached_fx_at, allow_network=True)
        fetched = fetch_feed(spec.url)
        raw_list = fetched.data or []
        found: Program | None = None
        for rec in raw_list:
            try:
                prog = spec.parser(rec)
            except Exception:
                continue
            if prog.uid == uid:
                found = apply_normalization(prog, rates)
                break
        if found is None:
            print(f"error: program {key!r} not found in {spec.filename}", file=sys.stderr)
            return 1
        history = store.compute_history(
            found,
            payout_raise_min_usd=cfg.scoring.payout_raise_min_usd,
            payout_raise_min_pct=cfg.scoring.payout_raise_min_pct,
        )
        breakdown = score_program(found, history, cfg)
        print(format_explain(found, history, breakdown))
        return 0
    finally:
        store.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bbwatch",
        description="Score public bug bounty programs and alert via Telegram.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    for name, help_text in (
        ("run", "Fetch feeds, update state, and emit opportunity alerts."),
        ("digest", "Fetch feeds and emit the deduplicated top-N digest."),
    ):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--dry-run", action="store_true", help="Print output; do not write or send.")
        p.add_argument("--no-cache", action="store_true", help="Bypass ETag/Last-Modified cache.")
        p.add_argument("--db", help="Path to SQLite state database.")
        p.add_argument("--config", help="Path to TOML config override.")
        if name == "run":
            p.add_argument("--digest", action="store_true", help="Also emit top-N digest.")
        else:
            p.add_argument("--top", type=int, help="Override digest size.")

    p_mark = sub.add_parser("mark", help="Record feedback or mute state for a program key.")
    p_mark.add_argument("key", help="Program key (platform:uid).")
    p_mark.add_argument("verdict", choices=VALID_VERDICTS, help="Feedback verdict or mute toggle.")
    p_mark.add_argument("--db", help="Path to SQLite state database.")

    p_explain = sub.add_parser("explain", help="Print gate and score breakdown for a program key.")
    p_explain.add_argument("key", help="Program key (platform:uid).")
    p_explain.add_argument("--db", help="Path to SQLite state database.")
    p_explain.add_argument("--config", help="Path to TOML config override.")

    p_stats = sub.add_parser("stats", help="Show SQLite store counts and feedback summary.")
    p_stats.add_argument("--db", help="Path to SQLite state database.")

    p_train = sub.add_parser("train", help="Compare learned logistic weights vs heuristic.")
    p_train.add_argument("--db", help="Path to SQLite state database.")

    p_err = sub.add_parser("notify-error", help="Send a plain workflow failure alert to Telegram.")
    p_err.add_argument("message", help="Failure description.")

    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(_normalize_argv(raw_argv))
    secrets = load_secrets()

    if args.command == "notify-error":
        cfg = load_config()
        _send_or_print_error(secrets, cfg, args.message, dry_run=False)
        return 0

    cfg_path = Path(args.config) if getattr(args, "config", None) else None
    cfg = load_config(cfg_path)
    db_path = _resolve_db_path(getattr(args, "db", None), secrets)

    if args.command == "run":
        return _execute_run(
            cfg=cfg,
            secrets=secrets,
            db_path=db_path,
            dry_run=args.dry_run,
            send_digest=args.digest,
            top_n_override=None,
            use_cache=not args.no_cache,
        )

    if args.command == "digest":
        return _execute_run(
            cfg=cfg,
            secrets=secrets,
            db_path=db_path,
            dry_run=args.dry_run,
            send_digest=True,
            top_n_override=args.top,
            use_cache=not args.no_cache,
        )

    if args.command == "explain":
        return _execute_explain(args.key, cfg=cfg, db_path=db_path)

    if args.command == "mark":
        with Store(db_path) as store:
            if args.verdict == "mute":
                ok = store.set_muted(args.key, True)
            elif args.verdict == "unmute":
                ok = store.set_muted(args.key, False)
            else:
                ok = store.record_feedback(args.key, args.verdict)
        if not ok:
            print(f"error: unknown program key {args.key!r}", file=sys.stderr)
            return 1
        print(f"ok: {args.key} -> {args.verdict}")
        return 0

    if args.command == "stats":
        with Store(db_path) as store:
            info = store.stats()
        print(
            f"programs={info['total_programs']} active={info['active_programs']} "
            f"muted={info['muted_programs']} assets={info['total_assets']} "
            f"runs={info['total_runs']}"
        )
        print(f"by_platform={info['by_platform']}")
        print(f"feedback={info['feedback']}")
        return 0

    if args.command == "train":
        with Store(db_path) as store:
            rows = store.list_feedback_with_scores()
        comparison = fit_and_compare(rows)
        if comparison is None:
            print(
                f"need at least {MIN_TRAINING_SAMPLES} binary labels (found/ignored); "
                f"have {sum(1 for r in rows if r[0] in {'found', 'ignored'})}"
            )
            return 0
        print(
            f"samples={comparison.samples} train={comparison.train_size} "
            f"test={comparison.test_size}\n"
            f"heuristic_log_loss={comparison.heuristic_log_loss:.4f} "
            f"model_log_loss={comparison.model_log_loss:.4f}\n"
            f"weights={comparison.learned_weights} bias={comparison.bias}\n"
            f"beats_heuristic={comparison.beats_heuristic}"
        )
        return 0

    return 2
