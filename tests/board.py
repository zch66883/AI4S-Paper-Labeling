"""Synthetic tests for the read-only dashboard, with no access to real devices."""
import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
from board import dashboard_rows


class Projection(unittest.TestCase):
    def test_counts(self):
        rows = [
            {"name": "qa", "server_time": 180, "usage": {"input": 100}, "blocks": [
                {"batch": "001", "state": "running", "device": "b", "until": 181},
                {"batch": "002", "state": "done", "count": 500, "device": "a"},
                {"batch": "003", "state": "running", "device": "a", "until": 222},
                {"batch": "004", "state": "running", "device": "a", "until": 190},
                {"batch": "005", "state": "running", "device": "z", "until": 180},
                {"batch": "006", "state": "running", "device": "a", "until": 1, "failures": 1},
                {"batch": "007", "state": "pending", "count": 4}
            ]},
            {"name": "other", "server_time": 180, "blocks": [
                {"batch": "001", "state": "error", "device": "b"}
            ]},
            {"name": "empty", "server_time": 180, "blocks": None},
        ]
        before = copy.deepcopy(rows)
        active, other, empty = dashboard_rows(rows)
        self.assertEqual(before, rows)
        self.assertEqual(set(active), {"name", "devices", "blocks"})
        self.assertTrue(all(set(b) == {"batch", "state"} for b in active["blocks"]))
        self.assertEqual(active["devices"], [
            {"device": "a", "agents": 2}, {"device": "b", "agents": 1}])
        self.assertEqual([b["state"] for b in active["blocks"]],
                         ["running", "done", "running", "running", "pending", "pending", "pending"])
        self.assertEqual(other["devices"], [])
        self.assertEqual(empty, {"name": "empty", "blocks": [], "devices": []})


if __name__ == "__main__":
    unittest.main()
