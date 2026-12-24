"""Unit tests for source parsers and conditional HTTP fetch behavior."""

from __future__ import annotations

import json
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from bbwatch.sources import (
    FeedNotFoundError,
    SchemaError,
    bugcrowd,
    fetch_feed,
    hackerone,
    intigriti,
    parse_bounty,
    yeswehack,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _load(name: str) -> list[dict[str, object]]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


class TestParsers(unittest.TestCase):
    def test_hackerone_uses_handle_and_filters_eligible(self) -> None:
        rows = _load("hackerone.json")
        prog = hackerone.parse_program(rows[0])
        self.assertEqual(prog.uid, "acme_sec")
        self.assertEqual(prog.key, "hackerone:acme_sec")
        self.assertEqual(len(prog.assets), 4)
        self.assertEqual(len(prog.eligible_assets), 3)
        self.assertEqual(prog.wildcard_count, 1)
        self.assertEqual(prog.avg_first_response_hours, 12.0)

        vdp = hackerone.parse_program(rows[1])
        self.assertFalse(vdp.offers_bounties)
        self.assertIsNone(vdp.avg_first_response_hours)

        paused = hackerone.parse_program(rows[3])
        self.assertFalse(paused.is_open)

    def test_bugcrowd_reads_targets_and_legacy_target_groups(self) -> None:
        rows = _load("bugcrowd.json")
        modern = bugcrowd.parse_program(rows[0])
        self.assertEqual(modern.uid, "acme-bbp")
        self.assertEqual(modern.max_bounty_raw, 12000.0)
        self.assertEqual(modern.currency, "USD")
        self.assertEqual(len(modern.eligible_assets), 3)
        self.assertEqual({a.asset_type for a in modern.assets}, {"api", "web", "mobile"})

        legacy = bugcrowd.parse_program(rows[1])
        self.assertEqual(legacy.uid, "legacy-layout")
        self.assertEqual(len(legacy.eligible_assets), 3)
        self.assertNotIn("blog.legacy.example", {a.identifier for a in legacy.assets})

    def test_intigriti_preserves_currency_and_confidentiality(self) -> None:
        rows = _load("intigriti.json")
        euro = intigriti.parse_program(rows[0])
        self.assertEqual(euro.uid, "53a05c4a-0fc0-45a0-b158-a7562b313f79")
        self.assertEqual(euro.max_bounty_raw, 5000.0)
        self.assertEqual(euro.currency, "EUR")
        self.assertTrue(euro.is_public)
        self.assertTrue(euro.is_open)

        private = intigriti.parse_program(rows[2])
        self.assertFalse(private.is_public)

    def test_yeswehack_handles_scalar_dict_and_flags_bad_schema(self) -> None:
        rows = _load("yeswehack.json")
        scalar = yeswehack.parse_program(rows[0])
        self.assertEqual(scalar.uid, "outscale")
        self.assertEqual(scalar.url, "https://yeswehack.com/programs/outscale")
        self.assertEqual(scalar.max_bounty_raw, 5000.0)
        self.assertEqual(scalar.currency, "EUR")

        drifted = yeswehack.parse_program(rows[1])
        self.assertEqual(drifted.max_bounty_raw, 4000.0)
        self.assertEqual(drifted.currency, "EUR")

        disabled = yeswehack.parse_program(rows[2])
        self.assertFalse(disabled.is_open)

        with self.assertRaises(ValueError):
            yeswehack.parse_program(rows[3])

    def test_parse_bounty_rejects_unexpected_shapes(self) -> None:
        self.assertEqual(parse_bounty(None), (None, None))
        self.assertEqual(parse_bounty(1500, "EUR"), (1500.0, "EUR"))
        self.assertEqual(parse_bounty({"value": 2500, "currency": "gbp"}), (2500.0, "GBP"))
        with self.assertRaises(ValueError):
            parse_bounty({"foo": 100})
        with self.assertRaises(ValueError):
            parse_bounty(True)


class TestFetchFeed(unittest.TestCase):
    def test_304_not_modified(self) -> None:
        hdrs = Message()
        hdrs["ETag"] = '"abc"'
        err = urllib.error.HTTPError("https://example/feed.json", 304, "Not Modified", hdrs, None)
        with patch("urllib.request.urlopen", side_effect=err):
            res = fetch_feed("https://example/feed.json", etag='"abc"')
        self.assertEqual(res.status, 304)
        self.assertIsNone(res.data)
        self.assertEqual(res.etag, '"abc"')

    def test_404_raises_immediately_without_retry(self) -> None:
        hdrs = Message()
        err = urllib.error.HTTPError("https://example/feed.json", 404, "Not Found", hdrs, None)
        sleeps: list[float] = []
        with (
            patch("urllib.request.urlopen", side_effect=err) as mock_open,
            self.assertRaises(FeedNotFoundError),
        ):
            fetch_feed("https://example/feed.json", retries=3, sleep_fn=sleeps.append)
        self.assertEqual(mock_open.call_count, 1)
        self.assertEqual(sleeps, [])

    def test_non_list_payload_raises_schema_error(self) -> None:
        class _Resp:
            status = 200
            headers = Message()

            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self) -> bytes:
                return b'{"error": "unexpected object"}'

        with (
            patch("urllib.request.urlopen", return_value=_Resp()),
            self.assertRaises(SchemaError),
        ):
            fetch_feed("https://example/feed.json")


if __name__ == "__main__":
    unittest.main()
