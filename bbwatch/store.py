"""SQLite persistence layer for history, asset diffing, cooldowns, cache, and feedback."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .models import Program, ProgramHistory, ScoreBreakdown

SCHEMA_VERSION = 1

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS programs (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,
    uid TEXT NOT NULL,
    name TEXT NOT NULL,
    org_key TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    max_bounty_usd REAL,
    max_bounty_raw REAL,
    currency TEXT,
    quality REAL NOT NULL DEFAULT 0.0,
    opportunity REAL NOT NULL DEFAULT 0.0,
    score REAL NOT NULL DEFAULT 0.0,
    muted INTEGER NOT NULL DEFAULT 0,
    notified_at TEXT,
    UNIQUE(platform, uid)
);

CREATE TABLE IF NOT EXISTS assets (
    program_id INTEGER NOT NULL,
    identifier TEXT NOT NULL,
    asset_type TEXT NOT NULL DEFAULT 'other',
    eligible INTEGER NOT NULL DEFAULT 1,
    in_scope INTEGER NOT NULL DEFAULT 1,
    max_severity TEXT,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    PRIMARY KEY(program_id, identifier),
    FOREIGN KEY(program_id) REFERENCES programs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started TEXT NOT NULL,
    finished TEXT,
    duration_s REAL,
    counts_json TEXT NOT NULL,
    errors TEXT NOT NULL DEFAULT '',
    alerted INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok'
);

CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY,
    program_id INTEGER NOT NULL,
    verdict TEXT NOT NULL,
    at TEXT NOT NULL,
    FOREIGN KEY(program_id) REFERENCES programs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS http_cache (
    url TEXT PRIMARY KEY,
    etag TEXT,
    last_modified TEXT,
    last_count INTEGER,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def utcnow_iso(now: datetime | None = None) -> str:
    ts = now or datetime.now(UTC)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=UTC)
    return ts.astimezone(UTC).replace(microsecond=0).isoformat()


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class HttpCacheEntry:
    url: str
    etag: str | None
    last_modified: str | None
    last_count: int | None
    updated_at: str


@dataclass(frozen=True, slots=True)
class StoredProgramRow:
    id: int
    platform: str
    uid: str
    name: str
    org_key: str
    url: str
    first_seen: str
    last_seen: str
    max_bounty_usd: float | None
    max_bounty_raw: float | None
    currency: str | None
    quality: float
    opportunity: float
    score: float
    muted: bool
    notified_at: str | None


class Store:
    """SQLite state store (stdlib sqlite3 only)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self._init_schema()

    def _init_schema(self) -> None:
        self.conn.executescript(_SCHEMA_SQL)
        version = int(self.conn.execute("PRAGMA user_version").fetchone()[0])
        if version == 0:
            self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif version > SCHEMA_VERSION:
            raise RuntimeError(
                f"state DB schema version {version} is newer than supported {SCHEMA_VERSION}"
            )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    # -- Metadata & FX cache -------------------------------------------------

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.conn.commit()

    def load_fx_cache(self) -> tuple[dict[str, float] | None, str | None]:
        raw = self.get_meta("fx_rates_json")
        updated = self.get_meta("fx_updated_at")
        if not raw:
            return None, None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None, None
        if not isinstance(data, dict):
            return None, None
        rates = {str(k).upper(): float(v) for k, v in data.items() if isinstance(v, (int, float))}
        return rates, updated

    def save_fx_cache(self, rates: dict[str, float], now: datetime | None = None) -> None:
        self.set_meta("fx_rates_json", json.dumps(rates, sort_keys=True))
        self.set_meta("fx_updated_at", utcnow_iso(now))

    def is_baseline(self) -> bool:
        if self.get_meta("baseline_done") == "1":
            return False
        count = int(self.conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0])
        return count == 0

    def mark_baseline_done(self) -> None:
        self.set_meta("baseline_done", "1")

    # -- HTTP cache ----------------------------------------------------------

    def get_http_cache(self, url: str) -> HttpCacheEntry | None:
        row = self.conn.execute(
            "SELECT url, etag, last_modified, last_count, updated_at FROM http_cache WHERE url = ?",
            (url,),
        ).fetchone()
        if not row:
            return None
        return HttpCacheEntry(
            url=str(row["url"]),
            etag=row["etag"],
            last_modified=row["last_modified"],
            last_count=row["last_count"],
            updated_at=str(row["updated_at"]),
        )

    def save_http_cache(
        self,
        url: str,
        *,
        etag: str | None,
        last_modified: str | None,
        last_count: int | None,
        now: datetime | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO http_cache(url, etag, last_modified, last_count, updated_at) "
            "VALUES(?, ?, ?, ?, ?) "
            "ON CONFLICT(url) DO UPDATE SET "
            "etag = excluded.etag, last_modified = excluded.last_modified, "
            "last_count = excluded.last_count, updated_at = excluded.updated_at",
            (url, etag, last_modified, last_count, utcnow_iso(now)),
        )
        self.conn.commit()

    # -- Program history & diffing -------------------------------------------

    def get_program_row(self, platform: str, uid: str) -> StoredProgramRow | None:
        row = self.conn.execute(
            "SELECT * FROM programs WHERE platform = ? AND uid = ?", (platform, uid)
        ).fetchone()
        return self._row_to_program(row) if row else None

    def get_program_row_by_key(self, key: str) -> StoredProgramRow | None:
        if ":" not in key:
            return None
        platform, uid = key.split(":", 1)
        return self.get_program_row(platform.strip(), uid.strip())

    def get_asset_identifiers(self, program_id: int) -> set[str]:
        rows = self.conn.execute(
            "SELECT identifier FROM assets WHERE program_id = ? AND in_scope = 1",
            (program_id,),
        ).fetchall()
        return {str(r["identifier"]) for r in rows}

    def compute_history(
        self,
        program: Program,
        *,
        now: datetime | None = None,
        payout_raise_min_usd: float = 500.0,
        payout_raise_min_pct: float = 0.10,
    ) -> ProgramHistory:
        """Compare incoming program against SQLite history without mutating DB."""
        current = now or datetime.now(UTC)
        row = self.get_program_row(program.platform, program.uid)
        if row is None:
            return ProgramHistory(is_new=True, age_days=0.0)

        first_dt = _parse_iso(row.first_seen) or current
        age_days = max(0.0, (current - first_dt).total_seconds() / 86400.0)

        prev_assets = self.get_asset_identifiers(row.id)
        new_assets = {a.identifier for a in program.eligible_assets}
        added = tuple(sorted(new_assets - prev_assets))
        removed = tuple(sorted(prev_assets - new_assets))

        payout_raised = False
        prev_usd = row.max_bounty_usd
        new_usd = program.max_bounty_usd
        if prev_usd is not None and new_usd is not None and new_usd > prev_usd:
            abs_delta = new_usd - prev_usd
            pct_delta = abs_delta / prev_usd if prev_usd > 0 else 1.0
            if abs_delta >= payout_raise_min_usd and pct_delta >= payout_raise_min_pct:
                payout_raised = True

        return ProgramHistory(
            is_new=False,
            age_days=age_days,
            added_assets=added,
            removed_assets=removed,
            payout_raised=payout_raised,
            prev_max_bounty_usd=prev_usd,
            muted=row.muted,
            last_notified_at=row.notified_at,
        )

    def in_cooldown(
        self,
        last_notified_at: str | None,
        cooldown_days: float,
        *,
        now: datetime | None = None,
    ) -> bool:
        if not last_notified_at or cooldown_days <= 0:
            return False
        last_dt = _parse_iso(last_notified_at)
        if last_dt is None:
            return False
        current = now or datetime.now(UTC)
        return (current - last_dt) < timedelta(days=cooldown_days)

    def upsert_program(
        self,
        program: Program,
        breakdown: ScoreBreakdown,
        *,
        now: datetime | None = None,
        mark_notified: bool = False,
    ) -> int:
        """Persist program and current eligible/in-scope assets atomically."""
        ts = utcnow_iso(now)
        existing = self.get_program_row(program.platform, program.uid)
        if existing is None:
            cur = self.conn.execute(
                "INSERT INTO programs("
                "platform, uid, name, org_key, url, first_seen, last_seen, "
                "max_bounty_usd, max_bounty_raw, currency, quality, opportunity, "
                "score, muted, notified_at"
                ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (
                    program.platform,
                    program.uid,
                    program.name,
                    program.org_key,
                    program.url,
                    ts,
                    ts,
                    program.max_bounty_usd,
                    program.max_bounty_raw,
                    program.currency,
                    breakdown.quality,
                    breakdown.opportunity,
                    breakdown.score,
                    ts if mark_notified else None,
                ),
            )
            program_id = int(cur.lastrowid or 0)
        else:
            program_id = existing.id
            notified_at = ts if mark_notified else existing.notified_at
            self.conn.execute(
                "UPDATE programs SET "
                "name = ?, org_key = ?, url = ?, last_seen = ?, "
                "max_bounty_usd = ?, max_bounty_raw = ?, currency = ?, "
                "quality = ?, opportunity = ?, score = ?, notified_at = ? "
                "WHERE id = ?",
                (
                    program.name,
                    program.org_key,
                    program.url,
                    ts,
                    program.max_bounty_usd,
                    program.max_bounty_raw,
                    program.currency,
                    breakdown.quality,
                    breakdown.opportunity,
                    breakdown.score,
                    notified_at,
                    program_id,
                ),
            )

        # Upsert current in-scope assets and mark removed ones out-of-scope.
        active_ids: set[str] = set()
        for asset in program.eligible_assets:
            active_ids.add(asset.identifier)
            self.conn.execute(
                "INSERT INTO assets("
                "program_id, identifier, asset_type, eligible, in_scope, "
                "max_severity, first_seen, last_seen"
                ") VALUES(?, ?, ?, ?, 1, ?, ?, ?) "
                "ON CONFLICT(program_id, identifier) DO UPDATE SET "
                "asset_type = excluded.asset_type, eligible = excluded.eligible, "
                "in_scope = 1, max_severity = excluded.max_severity, "
                "last_seen = excluded.last_seen",
                (
                    program_id,
                    asset.identifier,
                    asset.asset_type,
                    1 if asset.eligible else 0,
                    asset.max_severity,
                    ts,
                    ts,
                ),
            )

        prev_ids = self.get_asset_identifiers(program_id)
        removed = prev_ids - active_ids
        if removed:
            self.conn.executemany(
                "UPDATE assets SET in_scope = 0 WHERE program_id = ? AND identifier = ?",
                [(program_id, ident) for ident in removed],
            )
        return program_id

    def touch_platform(self, platform: str, now: datetime | None = None) -> int:
        """Refresh last_seen for unchanged (304) or skipped-anomaly platforms."""
        ts = utcnow_iso(now)
        cur = self.conn.execute(
            "UPDATE programs SET last_seen = ? WHERE platform = ?", (ts, platform)
        )
        return cur.rowcount

    def commit(self) -> None:
        self.conn.commit()

    def prune_stale(self, prune_days: float, *, now: datetime | None = None) -> int:
        """Delete programs not seen within `prune_days`."""
        current = now or datetime.now(UTC)
        cutoff = (current - timedelta(days=prune_days)).replace(microsecond=0).isoformat()
        cur = self.conn.execute("DELETE FROM programs WHERE last_seen < ?", (cutoff,))
        self.conn.commit()
        return cur.rowcount

    def list_active_programs(self, *, min_quality: float = 0.0) -> list[StoredProgramRow]:
        rows = self.conn.execute(
            "SELECT * FROM programs WHERE muted = 0 AND quality >= ? "
            "ORDER BY score DESC, quality DESC",
            (min_quality,),
        ).fetchall()
        return [self._row_to_program(r) for r in rows]

    # -- Feedback & mute -----------------------------------------------------

    def set_muted(self, key: str, muted: bool) -> bool:
        row = self.get_program_row_by_key(key)
        if row is None:
            return False
        self.conn.execute(
            "UPDATE programs SET muted = ? WHERE id = ?", (1 if muted else 0, row.id)
        )
        self.conn.commit()
        return True

    def record_feedback(self, key: str, verdict: str, *, now: datetime | None = None) -> bool:
        row = self.get_program_row_by_key(key)
        if row is None:
            return False
        self.conn.execute(
            "INSERT INTO feedback(program_id, verdict, at) VALUES(?, ?, ?)",
            (row.id, verdict, utcnow_iso(now)),
        )
        self.conn.commit()
        return True

    def feedback_summary(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT verdict, COUNT(*) AS cnt FROM feedback GROUP BY verdict"
        ).fetchall()
        return {str(r["verdict"]): int(r["cnt"]) for r in rows}

    def list_feedback_with_scores(self) -> list[tuple[str, float, float, float]]:
        """Return (verdict, quality, opportunity, score) rows for feedback inspection."""
        rows = self.conn.execute(
            "SELECT f.verdict, p.quality, p.opportunity, p.score "
            "FROM feedback f JOIN programs p ON p.id = f.program_id "
            "ORDER BY f.at ASC"
        ).fetchall()
        return [
            (str(r["verdict"]), float(r["quality"]), float(r["opportunity"]), float(r["score"]))
            for r in rows
        ]

    # -- Run log -------------------------------------------------------------

    def record_run(
        self,
        *,
        started: str,
        finished: str,
        duration_s: float,
        counts: dict[str, Any],
        errors: Iterable[str],
        alerted: int,
        status: str,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO runs(started, finished, duration_s, counts_json, errors, alerted, status) "
            "VALUES(?, ?, ?, ?, ?, ?, ?)",
            (
                started,
                finished,
                round(duration_s, 3),
                json.dumps(counts, sort_keys=True),
                "\n".join(errors),
                alerted,
                status,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def stats(self) -> dict[str, Any]:
        total_programs = int(self.conn.execute("SELECT COUNT(*) FROM programs").fetchone()[0])
        active_programs = int(
            self.conn.execute("SELECT COUNT(*) FROM programs WHERE quality > 0 AND muted = 0")
            .fetchone()[0]
        )
        muted_programs = int(
            self.conn.execute("SELECT COUNT(*) FROM programs WHERE muted = 1").fetchone()[0]
        )
        total_assets = int(
            self.conn.execute("SELECT COUNT(*) FROM assets WHERE in_scope = 1").fetchone()[0]
        )
        total_runs = int(self.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
        by_platform = {
            str(r["platform"]): int(r["cnt"])
            for r in self.conn.execute(
                "SELECT platform, COUNT(*) AS cnt FROM programs GROUP BY platform"
            ).fetchall()
        }
        return {
            "total_programs": total_programs,
            "active_programs": active_programs,
            "muted_programs": muted_programs,
            "total_assets": total_assets,
            "total_runs": total_runs,
            "by_platform": by_platform,
            "feedback": self.feedback_summary(),
        }

    @staticmethod
    def _row_to_program(row: sqlite3.Row) -> StoredProgramRow:
        return StoredProgramRow(
            id=int(row["id"]),
            platform=str(row["platform"]),
            uid=str(row["uid"]),
            name=str(row["name"]),
            org_key=str(row["org_key"]),
            url=str(row["url"]),
            first_seen=str(row["first_seen"]),
            last_seen=str(row["last_seen"]),
            max_bounty_usd=(
                float(row["max_bounty_usd"]) if row["max_bounty_usd"] is not None else None
            ),
            max_bounty_raw=(
                float(row["max_bounty_raw"]) if row["max_bounty_raw"] is not None else None
            ),
            currency=str(row["currency"]) if row["currency"] is not None else None,
            quality=float(row["quality"]),
            opportunity=float(row["opportunity"]),
            score=float(row["score"]),
            muted=bool(row["muted"]),
            notified_at=str(row["notified_at"]) if row["notified_at"] is not None else None,
        )
