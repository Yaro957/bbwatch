"""Unit tests for FX conversion, org normalization, and deduplication."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from bbwatch.normalize import apply_normalization, dedupe_by_org, registrable_domain, to_usd
from bbwatch.sources import bugcrowd, hackerone, intigriti

FIXTURES = Path(__file__).parent / "fixtures"
RATES = {"USD": 1.0, "EUR": 0.90, "GBP": 0.80}


def _load(name: str) -> list[dict[str, object]]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


class TestNormalize(unittest.TestCase):
    def test_fx_conversion_differentiates_currencies(self) -> None:
        eur_usd = to_usd(5000.0, "EUR", RATES)
        usd_usd = to_usd(5000.0, "USD", RATES)
        gbp_usd = to_usd(420.0, "GBP", RATES)
        assert eur_usd is not None and usd_usd is not None and gbp_usd is not None
        self.assertGreater(eur_usd, usd_usd)
        self.assertAlmostEqual(eur_usd, 5555.56, places=2)
        self.assertAlmostEqual(gbp_usd, 525.0, places=2)

    def test_unknown_currency_returns_none(self) -> None:
        self.assertIsNone(to_usd(1000.0, "ZZZ", RATES))

    def test_registrable_domain_handles_multipart_tld(self) -> None:
        self.assertEqual(registrable_domain("https://www.acme.com/security"), "acme.com")
        self.assertEqual(registrable_domain("https://shop.sterling.co.uk/"), "sterling.co.uk")
        self.assertEqual(registrable_domain("http://127.0.0.1"), "")

    def test_cross_platform_dedupe_keeps_highest_and_annotates(self) -> None:
        h1_acme = apply_normalization(hackerone.parse_program(_load("hackerone.json")[0]), RATES)
        bc_acme = apply_normalization(bugcrowd.parse_program(_load("bugcrowd.json")[0]), RATES)
        ig_euro = apply_normalization(intigriti.parse_program(_load("intigriti.json")[0]), RATES)

        self.assertEqual(h1_acme.org_key, "acme")
        self.assertEqual(bc_acme.org_key, "acme")

        deduped = dedupe_by_org([(h1_acme, 62.0), (bc_acme, 78.0), (ig_euro, 70.0)])
        self.assertEqual(len(deduped), 2)
        self.assertEqual(deduped[0][0].key, "bugcrowd:acme-bbp")
        self.assertEqual(deduped[0][0].also_on, ["hackerone"])
        self.assertEqual(deduped[1][0].key, ig_euro.key)


if __name__ == "__main__":
    unittest.main()
