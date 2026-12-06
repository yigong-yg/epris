import json
import unittest
from unittest.mock import patch

from epris.capture import SOURCE, capture, normalize_books, normalize_market


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.market = {
            "venue": "polymarket-international",
            "protocol": "v2",
            "condition_id": "0x" + "aa" * 32,
            "yes_token": "100",
            "no_token": "101",
            "collateral": "pUSD",
            "conversion": "unverified",
            "fee_rate": "0.01",
        }
        self.books = [
            {
                "market": self.market["condition_id"],
                "asset_id": token,
                "timestamp": "1782753357257",
                "asks": [{"price": "0.43", "size": "27"}],
                "bids": [],
            }
            for token in ("101", "100")
        ]

    @patch("epris.capture.time.time_ns", return_value=1782753357260000000)
    @patch("epris.capture.HTTPSConnection")
    def test_fetches_one_batch_and_maps_reordered_response(self, connection, now):
        response = connection.return_value.getresponse.return_value
        response.status = 200
        response.read.return_value = json.dumps(self.books).encode()
        event = capture(self.market)
        connection.assert_called_once_with("clob.polymarket.com", timeout=10)
        args, kwargs = connection.return_value.request.call_args
        self.assertEqual(args, ("POST", "/books"))
        self.assertEqual(json.loads(kwargs["body"]), [{"token_id": "100"}, {"token_id": "101"}])
        self.assertEqual(event["source"], SOURCE)
        self.assertEqual(event["received_ms"], 1782753357260)
        self.assertEqual(event["raw_books"], self.books)
        self.assertEqual(event["yes"], {
            "token": "100", "exchange_ms": 1782753357257, "asks": [["0.43", "27"]]
        })
        self.assertEqual(event["no"]["token"], "101")
        connection.return_value.close.assert_called_once()

    @patch("epris.capture._fetch_books")
    def test_rejects_invalid_manifest_before_read(self, fetch):
        for replacements in [
            {"protocol": "fixture-v1"}, {"venue": "polymarket-us"}, {"no_token": "100"},
            {"fee_rate": "nan"}, {"condition_id": "unknown"},
            {"conversion": " trailing "}, {"fee_rate": "0.1234567890123456789"},
        ]:
            with self.subTest(replacements=replacements), self.assertRaises(ValueError):
                capture(self.market | replacements)
        fetch.assert_not_called()

    def test_normalizes_manifest_and_reconstructs_books(self):
        market = normalize_market(self.market | {"condition_id": "0x" + "Aa" * 32})
        self.assertEqual(market, self.market)
        yes, no = normalize_books(market, self.books)
        self.assertEqual((yes["token"], no["token"]), ("100", "101"))

    @patch("epris.capture._fetch_books")
    def test_rejects_incomplete_or_inconsistent_books(self, fetch):
        for books in [
            self.books[:1], [self.books[0], self.books[0]],
            [self.books[0], self.books[1] | {"market": None}],
            [self.books[0], self.books[1] | {"market": "0x" + "bb" * 32}],
            [self.books[0], self.books[1] | {"timestamp": "1782753357"}],
            [self.books[0], self.books[1] | {"asks": [{"price": "NaN", "size": "5"}]}],
        ]:
            fetch.return_value = books, 1782753357260
            with self.subTest(books=books), self.assertRaises(ValueError):
                capture(self.market)

    @patch("epris.capture.HTTPSConnection")
    def test_rejects_http_failure_and_closes_connection(self, connection):
        response = connection.return_value.getresponse.return_value
        response.status = 429
        with self.assertRaisesRegex(ValueError, "HTTP 429"):
            capture(self.market)
        response.read.assert_not_called()
        connection.return_value.close.assert_called_once()
