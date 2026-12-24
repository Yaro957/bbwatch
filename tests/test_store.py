"""Unit tests for SQLite persistence, asset-set diffing, cooldown, mute, and pruning."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from bbwatch.config import load_config
from bbwatch.learn import fit_and_compare
from bbwatch.models import Asset, Program
from bbwatch.score import score_program
from bbwatch.store import Store


def _make_prog(
    *,
    uid: str = "acme",
    name: str = "Acme",
    assets: tuple[str, ...] = ("*.acme.com", "api.acme.com", "app.acme.com"),
    max_usd: float = 5000.0,
) -> Program:
    return Program(
        platform="bugcrowd",
        uid=uid,
        name=name,
        url=f"https://bugcrowd.com/engagements/{uid}",
        org_key="acme",
        assets=[Asset(a, "wildcard" if "*" in a else "web") for a in assets],
        offers_bounties=True,
        max_bounty_raw=max_usd,
        currency="USD",
        max_bounty_usd=max_usd,
    )


class TestStore(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "state.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_rename_preserves_history_and_asset_set_diff(self) -> None:
        t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        t1 = t0 + timedelta(days=3)
        with Store(self.db) as store:
            self.assertTrue(store.is_baseline())
            p0 = _make_prog(name="Old Name", assets=("a", "b", "c"))
            h0 = store.compute_history(p0, now=t0)
            b0 = score_program(p0, h0, self.cfg)
            store.upsert_program(p0, b0, now=t0, mark_notified=True)
            store.mark_baseline_done()
            store.commit()

            # Renamed + 1 removed ("b") + 3 added ("d", "e", "f")
            p1 = _make_prog(name="New Brand Name", assets=("a", "c", "d", "e", "f"))
            h1 = store.compute_history(p1, now=t1)
            self.assertFalse(h1.is_new)
            self.assertEqual(h1.added_assets, ("d", "e", "f"))
            self.assertEqual(h1.removed_assets, ("b",))
            self.assertTrue(store.in_cooldown(h1.last_notified_at, 7.0, now=t1))
            self.assertFalse(
                store.in_cooldown(h1.last_notified_at, 7.0, now=t0 + timedelta(days=8))
            )

    def test_payout_raise_threshold_filters_fx_noise(self) -> None:
        t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        with Store(self.db) as store:
            p0 = _make_prog(max_usd=5000.0)
            b0 = score_program(p0, store.compute_history(p0, now=t0), self.cfg)
            store.upsert_program(p0, b0, now=t0)
            store.commit()

            # Tiny FX wobble (+$40) must NOT trigger payout_raised.
            h_small = store.compute_history(_make_prog(max_usd=5040.0), now=t0 + timedelta(days=1))
            self.assertFalse(h_small.payout_raised)

            # Meaningful raise (+$2000, +40%) triggers payout_raised.
            h_big = store.compute_history(_make_prog(max_usd=7000.0), now=t0 + timedelta(days=1))
            self.assertTrue(h_big.payout_raised)

    def test_mute_feedback_prune_and_touch(self) -> None:
        t0 = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
        with Store(self.db) as store:
            p = _make_prog(uid="prog1")
            b = score_program(p, store.compute_history(p, now=t0), self.cfg)
            store.upsert_program(p, b, now=t0)
            store.commit()

            self.assertTrue(store.set_muted("bugcrowd:prog1", True))
            row = store.get_program_row("bugcrowd", "prog1")
            assert row is not None
            self.assertTrue(row.muted)

            self.assertTrue(store.record_feedback("bugcrowd:prog1", "found", now=t0))
            self.assertEqual(store.feedback_summary(), {"found": 1})

            # Touch refreshes last_seen so prune_stale does not delete on 304.
            store.touch_platform("bugcrowd", now=t0 + timedelta(days=25))
            store.commit()
            self.assertEqual(store.prune_stale(30.0, now=t0 + timedelta(days=35)), 0)
            self.assertEqual(store.prune_stale(30.0, now=t0 + timedelta(days=60)), 1)

    def test_learn_requires_minimum_labels_and_fits(self) -> None:
        self.assertIsNone(fit_and_compare([("found", 80.0, 1.0, 80.0)] * 10))
        rows = [
            ("found", 85.0, 0.9, 85.0) if i % 2 == 0 else ("ignored", 40.0, 0.1, 35.0)
            for i in range(60)
        ]
        comp = fit_and_compare(rows)
        assert comp is not None
        self.assertEqual(comp.samples, 60)
        self.assertGreater(comp.learned_weights[0], 0.0)


if __name__ == "__main__":
    unittest.main()
