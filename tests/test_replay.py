import json
import hashlib
import unittest
from copy import deepcopy
from decimal import Decimal

from epris.capture import SOURCE
from epris.replay import replay


def snapshot(event, time, yes="0.45", no="0.49", condition="cond-1"):
    return {
        "event_id": event, "received_ms": time,
        "market": {"venue": "polymarket-international", "protocol": "fixture-v1",
                   "condition_id": condition, "yes_token": "yes", "no_token": "no",
                   "collateral": "UNIT", "conversion": "fixture-merge", "fee_rate": "0.01"},
        "yes": {"token": "yes", "exchange_ms": time, "asks": [[yes, "100"]]},
        "no": {"token": "no", "exchange_ms": time, "asks": [[no, "100"]]},
    }


def public_snapshot(event, time):
    row = snapshot(event, time, condition="0x" + "ab" * 32)
    row["market"].update(protocol="v1", collateral="USDC", conversion="pair",
                         yes_token="123", no_token="456")
    row["source"] = SOURCE
    row["raw_books"] = []
    for side in ("yes", "no"):
        book = row[side]
        token = row["market"][side + "_token"]
        book["token"] = token
        row["raw_books"].append({
            "market": row["market"]["condition_id"], "asset_id": token, "timestamp": str(time),
            "neg_risk": False,
            "asks": [{"price": price, "size": size} for price, size in book["asks"]],
        })
    return row


class ReplayTests(unittest.TestCase):
    def test_multilevel_fees_and_conversion_at_size(self):
        books = [snapshot("a", 10), snapshot("b", 110)]
        for book in books:
            book["yes"]["asks"] = [["0.49", "9"], ["0.40", "1"]]
        report = replay(books, conversion_cost="0.02")
        # Cost is 4.81 YES + 4.90 NO + 0.02 conversion.
        # Fees are calculated for the three consumed levels separately.
        expected = Decimal("0.27") - Decimal("0.01") * (
            Decimal("0.4") * Decimal("0.6") + 19 * Decimal("0.49") * Decimal("0.51")
        )
        self.assertEqual(Decimal(report["observations"][0]["quoted_edge"]), expected)
        self.assertEqual(report["reason_counts"], {"no_confirmation": 1, "surviving_quote": 1})
        self.assertEqual(report["observations"][0]["confirmation_event_id"], "b")
        json.dumps(report, allow_nan=False)

    def test_initial_checks(self):
        book = snapshot("a", 2000)
        cases = [
            ({"received_ms": 3500}, "stale_book"),
            ({"received_ms": 1800}, "future_book"),
            ({"no": {**book["no"], "exchange_ms": 1800}}, "skewed_books"),
            ({"no": {**book["no"], "asks": [["0.1", "9.99"]]}}, "insufficient_depth"),
            ({"no": {**book["no"], "token": "yes"}}, "token_mismatch"),
            ({"market": {**book["market"], "protocol": "unknown"}}, "unsupported_terms"),
            ({"market": {**book["market"], "conversion": "other"}}, "unsupported_terms"),
            ({"market": {**book["market"], "venue": "polymarket-us"}}, "unsupported_terms"),
            ({"market": {**book["market"], "no_token": "yes"},
              "no": {**book["no"], "token": "yes"}}, "token_mismatch"),
        ]
        for updates, reason in cases:
            with self.subTest(reason=reason):
                self.assertEqual(replay([book | updates])["reason_counts"], {reason: 1})

    def test_no_cherry_picking(self):
        # An intermediate book moves outside the original YES price cap even
        # though the net edge improves. A later recovery cannot revive it.
        books = [snapshot("a", 100), snapshot("b", 150, yes="0.46", no="0.40"),
                 snapshot("c", 200)]
        first = replay(books)["observations"][0]
        self.assertEqual((first["reason"], first["confirmation_event_id"]), ("leg_limit_exceeded", "b"))

    def test_delay_checks_at_first_due_book_in_same_condition(self):
        books = [snapshot("a", 100), snapshot("other", 200, condition="cond-2"),
                 snapshot("b", 250), snapshot("c", 260)]
        books[2]["no"]["asks"] = []
        first = replay(books)["observations"][0]
        self.assertEqual((first["reason"], first["confirmation_event_id"]),
                         ("confirmation_insufficient_depth", "b"))

    def test_confirmation_gap_metadata_and_exchange_clock(self):
        original = snapshot("a", 100)
        for reason, second in [
            ("confirmation_gap", snapshot("b", 2000)),
            ("market_changed", snapshot("b", 200)),
            ("unrefreshed_book", snapshot("b", 200)),
            ("book_clock_regressed", snapshot("b", 200)),
        ]:
            with self.subTest(reason=reason):
                if reason == "market_changed":
                    second["market"]["fee_rate"] = "0.02"
                if reason == "unrefreshed_book":
                    second["no"]["exchange_ms"] = 100
                if reason == "book_clock_regressed":
                    second["no"]["exchange_ms"] = 99
                self.assertEqual(replay([original, second], max_skew_ms=200)["observations"][0]["reason"], reason)

    def test_decimal_bounds_and_chronology(self):
        for value in ["0", "Infinity", "NaN", "-1", "1e50"]:
            with self.subTest(value=value), self.assertRaises(ValueError):
                replay([], quantity=value)
        with self.assertRaises(ValueError):
            replay([], delay_ms=True)
        with self.assertRaises(ValueError):
            replay([snapshot("a", 200), snapshot("b", 100)])
        self.assertEqual(replay([])["observations"], [])

    def test_clock_rollback_between_intermediate_observations(self):
        books = [snapshot("a", 100), snapshot("b", 160), snapshot("c", 200)]
        books[2]["no"]["exchange_ms"] = 140
        self.assertEqual(replay(books)["observations"][0]["reason"], "book_clock_regressed")

    def test_public_manifest_required_and_isolated_from_fixtures(self):
        start = 1780000000000
        rows = [public_snapshot("a", start), public_snapshot("b", start + 100)]
        market = rows[0]["market"]
        self.assertEqual(replay(rows)["reason_counts"], {"unsupported_terms": 2})
        rows.append(snapshot("fixture", start + 200))
        report = replay(rows, public_market=market)
        self.assertEqual(report["reason_counts"],
                         {"surviving_quote": 1, "no_confirmation": 1, "public_market_mismatch": 1})
        self.assertEqual(report["config"]["public_market"], market)
        self.assertIn("operator assumptions", report["methodology"])
        with self.assertRaises(ValueError):
            replay([], public_market=snapshot("invalid", 0)["market"])

    def test_public_books_and_terms_must_agree(self):
        book = public_snapshot("a", 1780000000000)
        for field, value in [
            ("fee_rate", "0"), ("condition_id", "0x" + "12" * 32), ("collateral", "USD"),
            ("conversion", "other"), ("yes_token", "999"), ("protocol", "v2"),
        ]:
            with self.subTest(field=field):
                market = dict(book["market"], **{field: value})
                self.assertEqual(replay([book], public_market=market)["reason_counts"],
                                 {"public_market_mismatch": 1})
        for change, reason in [
            ("source", "public_source_mismatch"), ("missing", "public_books_mismatch"),
            ("wrong token", "public_books_mismatch"), ("timestamp", "public_books_mismatch"),
            ("price", "public_books_mismatch"), ("condition", "public_books_mismatch"),
        ]:
            with self.subTest(change=change):
                row = deepcopy(book)
                if change == "source":
                    row["source"] = SOURCE + "/other"
                elif change == "missing":
                    del row["raw_books"]
                elif change == "wrong token":
                    row["raw_books"][0]["asset_id"] = row["raw_books"][1]["asset_id"]
                elif change == "timestamp":
                    row["raw_books"][0]["timestamp"] = "1780000000001"
                elif change == "price":
                    row["raw_books"][0]["asks"][0]["price"] = "0.22"
                elif change == "condition":
                    row["raw_books"][1]["market"] = "0x" + "00" * 32
                self.assertEqual(replay([row], public_market=book["market"])["reason_counts"], {reason: 1})

    def test_dataset_hash_covers_rejected_rows_and_original_bytes_convention(self):
        rows = [snapshot("é", 10), snapshot("a", 10)]
        rows[1]["no"]["asks"] = []
        encoded = "".join(json.dumps(row, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
                          + "\n" for row in rows).encode("ascii")
        report = replay(rows)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(report["dataset_sha256"], hashlib.sha256(encoded).hexdigest())
        self.assertNotEqual(report["dataset_sha256"], replay(reversed(rows))["dataset_sha256"])
        rows[1]["extra"] = "provenance"
        self.assertNotEqual(report["dataset_sha256"], replay(rows)["dataset_sha256"])

    def test_threshold_strict_and_fee_erases_displayed_discount(self):
        book = snapshot("a", 100, yes="0.49", no="0.50")
        book["market"]["fee_rate"] = "0.05"
        row = replay([book], quantity="100")["observations"][0]
        self.assertEqual(Decimal(row["quoted_edge"]), Decimal("-1.4995"))
        self.assertEqual(row["reason"], "below_threshold")
        book["market"]["fee_rate"] = "0"
        self.assertEqual(replay([book], quantity="100", min_edge="1")["reason_counts"], {"below_threshold": 1})
