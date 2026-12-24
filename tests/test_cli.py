"""End-to-end CLI tests using recorded fixtures and a temp SQLite store."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from bbwatch import cli
from bbwatch.sources import FetchResult

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture_fetch(url: str, **_: object) -> FetchResult:
    if "hackerone" in url:
        name = "hackerone.json"
    elif "bugcrowd" in url:
        name = "bugcrowd.json"
    elif "intigriti" in url:
        name = "intigriti.json"
    else:
        name = "yeswehack.json"
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return FetchResult(status=200, data=data, etag='"etag-1"', last_modified="Mon, 01 Jan 2026")


class TestCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "state.db"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_baseline_run_digest_mark_and_explain(self) -> None:
        out = io.StringIO()
        with (
            patch("bbwatch.cli.fetch_feed", side_effect=_fixture_fetch),
            patch(
                "bbwatch.cli.resolve_fx_rates",
                return_value=({"USD": 1.0, "EUR": 0.9, "GBP": 0.8}, False, None),
            ),
            redirect_stdout(out),
        ):
            rc = cli.main(["run", "--db", str(self.db)])
        self.assertEqual(rc, 0)
        text = out.getvalue()
        self.assertIn("Top ", text)
        self.assertIn("fetched h1=4 bc=3 ig=3 ywh=4", text)

        # Second run with identical fixtures emits no NEW alerts.
        out2 = io.StringIO()
        with (
            patch("bbwatch.cli.fetch_feed", side_effect=_fixture_fetch),
            patch(
                "bbwatch.cli.resolve_fx_rates",
                return_value=({"USD": 1.0, "EUR": 0.9, "GBP": 0.8}, False, None),
            ),
            redirect_stdout(out2),
        ):
            rc2 = cli.main(["run", "--no-cache", "--db", str(self.db)])
        self.assertEqual(rc2, 0)
        self.assertIn("alerts 0", out2.getvalue())

        # Mark and stats work against persisted DB.
        out3 = io.StringIO()
        with redirect_stdout(out3):
            self.assertEqual(
                cli.main(["mark", "bugcrowd:acme-bbp", "found", "--db", str(self.db)]), 0
            )
            self.assertEqual(cli.main(["stats", "--db", str(self.db)]), 0)
        self.assertIn("found", out3.getvalue())

        # Explain prints gates and term breakdown.
        out4 = io.StringIO()
        with (
            patch("bbwatch.cli.fetch_feed", side_effect=_fixture_fetch),
            patch(
                "bbwatch.cli.resolve_fx_rates",
                return_value=({"USD": 1.0, "EUR": 0.9, "GBP": 0.8}, False, None),
            ),
            redirect_stdout(out4),
        ):
            self.assertEqual(
                cli.main(
                    [
                        "explain",
                        "intigriti:53a05c4a-0fc0-45a0-b158-a7562b313f79",
                        "--db",
                        str(self.db),
                    ]
                ),
                0,
            )
        self.assertIn("Gates:", out4.getvalue())
        self.assertIn("5,000 EUR", out4.getvalue())

    def test_legacy_digest_flag_and_dry_run_do_not_create_db(self) -> None:
        fresh_db = Path(self.tmp.name) / "nonexistent.db"
        out = io.StringIO()
        with (
            patch("bbwatch.cli.fetch_feed", side_effect=_fixture_fetch),
            patch(
                "bbwatch.cli.resolve_fx_rates",
                return_value=({"USD": 1.0, "EUR": 0.9, "GBP": 0.8}, False, None),
            ),
            redirect_stdout(out),
        ):
            rc = cli.main(["--digest", "--dry-run", "--db", str(fresh_db)])
        self.assertEqual(rc, 0)
        self.assertFalse(fresh_db.exists())


if __name__ == "__main__":
    unittest.main()
