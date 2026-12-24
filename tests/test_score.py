"""Unit tests for the gated scoring model and opportunity freshness logic."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from bbwatch.config import load_config
from bbwatch.models import ProgramHistory
from bbwatch.normalize import apply_normalization
from bbwatch.score import score_program
from bbwatch.sources import bugcrowd, hackerone, intigriti

FIXTURES = Path(__file__).parent / "fixtures"
RATES = {"USD": 1.0, "EUR": 0.90, "GBP": 0.80}


def _load(name: str) -> list[dict[str, object]]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


class TestScoring(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = load_config()

    def test_gated_out_programs_score_exact_zero(self) -> None:
        h1_rows = _load("hackerone.json")
        vdp = apply_normalization(hackerone.parse_program(h1_rows[1]), RATES)
        low_sev = apply_normalization(hackerone.parse_program(h1_rows[2]), RATES)
        paused = apply_normalization(hackerone.parse_program(h1_rows[3]), RATES)
        tiny_bc = apply_normalization(bugcrowd.parse_program(_load("bugcrowd.json")[2]), RATES)
        priv_ig = apply_normalization(intigriti.parse_program(_load("intigriti.json")[2]), RATES)

        for prog, expected_gate in (
            (vdp, "bounty_eligible"),
            (low_sev, "severity_ok"),
            (paused, "open"),
            (tiny_bc, "min_bounty"),
            (priv_ig, "public"),
        ):
            res = score_program(prog, ProgramHistory(is_new=False, age_days=20.0), self.cfg)
            self.assertEqual(res.quality, 0.0)
            self.assertEqual(res.score, 0.0)
            self.assertEqual(res.opportunity, 0.0)
            self.assertIn(expected_gate, res.failed_gates)

    def test_currency_floor_passes_gbp_above_usd_floor(self) -> None:
        # 420 GBP / 0.80 = $525 USD >= $500 floor!
        ig_gbp = apply_normalization(intigriti.parse_program(_load("intigriti.json")[1]), RATES)
        res = score_program(ig_gbp, ProgramHistory(is_new=False, age_days=20.0), self.cfg)
        self.assertTrue(res.passed_gates)
        self.assertGreater(res.quality, 0.0)

    def test_freshness_and_scope_growth_raise_opportunity(self) -> None:
        bc_acme = apply_normalization(bugcrowd.parse_program(_load("bugcrowd.json")[0]), RATES)
        fresh = score_program(bc_acme, ProgramHistory(is_new=True, age_days=0.0), self.cfg)
        old_flat = score_program(bc_acme, ProgramHistory(is_new=False, age_days=30.0), self.cfg)
        old_jump = score_program(
            bc_acme,
            ProgramHistory(
                is_new=False,
                age_days=30.0,
                added_assets=("a.acme.com", "b.acme.com", "c.acme.com", "d.acme.com", "e.acme.com"),
            ),
            self.cfg,
        )
        old_pay = score_program(
            bc_acme, ProgramHistory(is_new=False, age_days=30.0, payout_raised=True), self.cfg
        )

        self.assertEqual(fresh.o_new, 1.0)
        self.assertEqual(old_flat.opportunity, 0.0)
        self.assertGreater(old_flat.score, 0.0)  # Digest still ranks stable programs.
        self.assertGreater(fresh.score, old_flat.score)
        self.assertEqual(old_jump.o_scope, 1.0)
        self.assertEqual(old_pay.o_pay, 1.0)

    def test_known_sweet_spot_payout_beats_unknown_h1_prior(self) -> None:
        h1_acme = apply_normalization(hackerone.parse_program(_load("hackerone.json")[0]), RATES)
        bc_acme = apply_normalization(bugcrowd.parse_program(_load("bugcrowd.json")[0]), RATES)
        hist = ProgramHistory(is_new=False, age_days=30.0)
        s_h1 = score_program(h1_acme, hist, self.cfg)
        s_bc = score_program(bc_acme, hist, self.cfg)
        self.assertGreater(s_bc.payout, s_h1.payout)


if __name__ == "__main__":
    unittest.main()
