"""Unit tests for Telegram HTML chunking, escaping, and 429 retry handling."""

from __future__ import annotations

import unittest
import urllib.error
from email.message import Message
from io import BytesIO
from unittest.mock import patch

from bbwatch.models import AlertEvent, Asset, Program, ScoreBreakdown
from bbwatch.notify import (
    NotifyError,
    chunk_html_blocks,
    format_alert_html,
    format_heartbeat,
    send_telegram,
)


class TestNotify(unittest.TestCase):
    def test_chunking_preserves_block_boundaries(self) -> None:
        blocks = ["block-a " * 20, "block-b " * 20, "block-c " * 20]
        chunks = chunk_html_blocks(blocks, max_chars=250)
        self.assertGreaterEqual(len(chunks), 2)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 250)
            # Each full block remains intact inside one chunk.
            for b in blocks:
                stripped = b.strip()
                if stripped[:15] in chunk:
                    self.assertIn(stripped, chunk)

    def test_alert_html_escapes_user_controlled_strings(self) -> None:
        prog = Program(
            platform="hackerone",
            uid="evil_co",
            name="Evil <script>&Co",
            url='https://example.com/a"b',
            org_key="evilco",
            assets=[Asset("*.evil.test", "wildcard")],
            offers_bounties=True,
        )
        bd = ScoreBreakdown(
            gates={"open": True},
            gate_product=1.0,
            response=0.8,
            surface=0.7,
            payout=0.5,
            scope=0.6,
            severity_factor=1.0,
            quality=68.0,
            o_new=1.0,
            o_scope=0.0,
            o_pay=0.0,
            opportunity=1.0,
            score=68.0,
            opportunity_product=68.0,
        )
        text = format_alert_html(AlertEvent("NEW", prog, bd, "new <test>"))
        self.assertIn("Evil &lt;script&gt;&amp;Co", text)
        self.assertIn("&quot;", text)
        self.assertNotIn("<script>", text)

    def test_heartbeat_format(self) -> None:
        line = format_heartbeat({"h1": "425", "bc": "296"}, 182, 3, 6.24, 0)
        self.assertEqual(line, "fetched h1=425 bc=296 | scored 182 | alerts 3 | 6.2s")

    def test_send_telegram_retries_on_429_and_hides_token(self) -> None:
        hdrs = Message()
        err429 = urllib.error.HTTPError(
            "https://api.telegram.org/botSECRET/sendMessage",
            429,
            "Too Many Requests",
            hdrs,
            BytesIO(b'{"ok":false,"parameters":{"retry_after":2}}'),
        )

        class _OkResp:
            def __enter__(self) -> _OkResp:
                return self

            def __exit__(self, *_: object) -> None:
                return None

            def read(self) -> bytes:
                return b'{"ok":true}'

        sleeps: list[float] = []
        with patch("urllib.request.urlopen", side_effect=[err429, _OkResp()]):
            sent = send_telegram("SECRET", "123", ["hello"], sleep_fn=sleeps.append)
        self.assertEqual(sent, 1)
        self.assertEqual(sleeps, [3.0])

        err401 = urllib.error.HTTPError(
            "https://api.telegram.org/botSUPERSECRET/sendMessage",
            401,
            "Unauthorized",
            hdrs,
            BytesIO(b'{"ok":false,"description":"Unauthorized"}'),
        )
        with (
            patch("urllib.request.urlopen", side_effect=err401),
            self.assertRaises(NotifyError) as ctx,
        ):
            send_telegram("SUPERSECRET", "123", ["hello"], retries=1)
        self.assertNotIn("SUPERSECRET", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
