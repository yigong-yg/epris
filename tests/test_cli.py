import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]


class CommandLineTests(unittest.TestCase):
    def test_documented_example_and_retry(self):
        with TemporaryDirectory() as folder:
            db = Path(folder) / "nested" / "demo.sqlite"

            def run(*args):
                result = subprocess.run(
                    [sys.executable, "-B", "-m", "epris", *args],
                    cwd=ROOT, capture_output=True, text=True, check=True,
                )
                return json.loads(result.stdout)

            args = ("record", "examples/quotes.ndjson", "--db", str(db))
            self.assertEqual(run(*args), {"inserted": 4})
            first = run("replay", "--db", str(db))
            self.assertEqual(first["reason_counts"], {
                "below_threshold": 1, "insufficient_depth": 1,
                "leg_limit_exceeded": 1, "surviving_quote": 1,
            })
            self.assertEqual(run(*args), {"inserted": 0})
            self.assertEqual(run("replay", "--db", str(db)), first)
