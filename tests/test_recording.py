import json
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from epris.recording import load, record, record_snapshot


def snapshot(event_id="s1", received_ms=100):
    return {
        "event_id": event_id,
        "received_ms": received_ms,
        "market": {
            "venue": "polymarket-international",
            "protocol": "fixture-v1",
            "condition_id": "fixture-condition",
            "yes_token": "token-yes",
            "no_token": "token-no",
            "collateral": "fixture-dollar",
            "conversion": "fixture-merge",
            "fee_rate": "0.01",
        },
        "yes": {"token": "token-yes", "exchange_ms": 90, "asks": [["0.49", "100"]]},
        "no": {"token": "token-no", "exchange_ms": 95, "asks": [["0.50", "100"]]},
        "source": "synthetic",
        "raw_books": [{"hash": "fixture-hash"}],
    }


class RecordingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.source = Path(temp.name, "snapshots.ndjson")
        self.db = Path(temp.name, "journal.db")

    def write(self, *snapshots):
        self.source.write_text("".join(json.dumps(s) + "\n" for s in snapshots), encoding="utf-8")

    def test_idempotent_sorted_replay_with_frozen_registry(self):
        a, b, c = snapshot("a"), snapshot("b"), snapshot("c", 101)
        c["market"].update(protocol="future-v2", fee_rate="0.015")
        self.write(c, b, a, b)
        self.assertEqual(record(self.source, self.db), 3)
        self.assertEqual(record(self.source, self.db), 0)
        self.assertEqual(list(load(self.db)), [a, b, c])
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM market_versions").fetchone(), (2,))

    def test_single_capture_and_import_share_identity(self):
        capture = snapshot()
        self.assertEqual(record_snapshot(capture, self.db), 1)
        self.assertEqual(capture, snapshot())
        self.write(capture)
        self.assertEqual(record(self.source, self.db), 0)
        self.assertEqual(record_snapshot(capture, self.db), 0)
        self.assertEqual(list(load(self.db)), [capture])

    def test_failed_single_capture_keeps_original_snapshot(self):
        record_snapshot(snapshot(), self.db)
        conflict = snapshot()
        conflict["yes"]["asks"] = []
        with self.assertRaisesRegex(ValueError, "conflicting payload"):
            record_snapshot(conflict, self.db)
        self.assertEqual(list(load(self.db)), [snapshot()])

    def test_conflict_rolls_back_entire_batch(self):
        self.write(snapshot())
        record(self.source, self.db)
        changed = snapshot()
        changed["market"]["fee_rate"] = "0.20"
        self.write(snapshot("new"), changed)
        with self.assertRaisesRegex(ValueError, "line 2: conflicting payload"):
            record(self.source, self.db)
        self.assertEqual(list(load(self.db)), [snapshot()])

    def test_book_identity_and_price_integrity(self):
        bad_inputs = [
            ({"token": "token-no"}, "differs"),
            ({"asks": [["0.1", "1"], ["0.10", "3"]]}, "duplicate price"),
            ({"asks": [["1.1", "2"]]}, "positive size"),
            ({"asks": [["0.4", "0"]]}, "positive size"),
            ({"asks": [["NaN", "1"]]}, "decimal string"),
            ({"asks": [["0.3", "1e30"]]}, "decimal string"),
            ({"exchange_ms": True}, "timestamp"),
        ]
        for update, error in bad_inputs:
            with self.subTest(update=update):
                bad = snapshot()
                bad["yes"].update(update)
                self.write(bad)
                with self.assertRaisesRegex(ValueError, error):
                    record(self.source, self.db)

    def test_duplicate_json_keys_are_ambiguous(self):
        self.source.write_text('{"event_id":"first","event_id":"second"}', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "duplicate JSON field"):
            record(self.source, self.db)

    def test_concurrent_retries(self):
        self.write(snapshot())
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: record(self.source, self.db), range(2)))
        self.assertEqual(sorted(results), [0, 1])
        self.assertEqual(list(load(self.db)), [snapshot()])

    def test_read_missing_db_does_not_create_file(self):
        with self.assertRaises(sqlite3.OperationalError):
            list(load(self.db))
        self.assertFalse(self.db.exists())

    def test_unrelated_db_is_preserved(self):
        with closing(sqlite3.connect(self.db)) as con:
            con.execute("CREATE TABLE other (id INTEGER)")
        self.write(snapshot())
        with self.assertRaisesRegex(ValueError, "epris snapshot journal"):
            record(self.source, self.db)
        with closing(sqlite3.connect(self.db)) as con:
            tables = con.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
            self.assertEqual(tables, [("other",)])
