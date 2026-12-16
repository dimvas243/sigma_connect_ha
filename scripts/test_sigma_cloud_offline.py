"""Offline regression tests for cloud cache and history parsing."""
import unittest
from datetime import datetime, timezone
from pathlib import Path
import sys
import types

package = types.ModuleType("sigma_cloud_test")
package.__path__ = [str(Path(__file__).resolve().parents[1] /
                        "custom_components" / "sigma_connect_ha")]
sys.modules[package.__name__] = package
from sigma_cloud_test.cloud_state import CloudState, StateError
from sigma_cloud_test.cloud_client import parse_history, last_mains_event, CloudError, RetryBackoff


def panel(serial):
    return {"serial_number": serial, "status": 1,
            "lastDetect": "2026-12-15T18:00:00Z",
            "sections": [{"id": "1", "state": "000",
                          "zones": [{"id": "4", "state": "1", "bypass": "2"},
                                    {"id": "7", "state": "1", "bypass": "2"}]},
                         {"id": "2", "zones": [{"id": "4", "state": "1"}]}]}


def change(*sections):
    return {"serial_number": "A", "changes": {"sections": list(sections)}}


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.cache = CloudState()
        self.cache.replace([panel("A"), panel("B")])

    def test_partial_update_and_empty_zones(self):
        patch = change({"id": "1", "zones": [{"id": "7", "state": "2"}]},
                       {"id": "2", "zones": []})
        self.assertTrue(self.cache.apply(patch))
        self.assertFalse(self.cache.apply(patch))
        data = self.cache.snapshot()
        self.assertEqual(data["A"]["sections"]["1"]["zones"]["7"],
                         {"id": "7", "state": "2", "bypass": "2"})
        self.assertEqual(len(data["A"]["sections"]["2"]["zones"]), 1)
        self.assertEqual(data["B"]["sections"]["1"]["zones"]["7"]["state"], "1")

    def test_atomic_rejection(self):
        before = self.cache.snapshot()
        with self.assertRaises(StateError):
            self.cache.apply(change({"id": "1", "state": "100"},
                                    {"id": "2", "zones": [{"id": "99"}]}))
        self.assertEqual(before, self.cache.snapshot())

    def test_snapshot_isolation(self):
        data = self.cache.snapshot()
        data["A"]["sections"].clear()
        self.assertEqual(len(self.cache.snapshot()["A"]["sections"]), 2)

    def test_metadata_does_not_overwrite_push(self):
        self.cache.apply(change({"id": "1", "state": "100"}))
        self.cache.update_metadata([panel("A"), panel("B")])
        self.assertEqual(self.cache.snapshot()["A"]["sections"]["1"]["state"], "100")

    def test_availability(self):
        now = datetime(2026, 12, 15, 18, 1, tzinfo=timezone.utc)
        self.assertFalse(self.cache.available("A", now))
        self.cache.connected = True
        self.assertTrue(self.cache.available("A", now))
        self.assertFalse(self.cache.available("A", now.replace(minute=3)))

    def test_structure_change(self):
        with self.assertRaises(StateError):
            self.cache.update_metadata([panel("A")])


class HistoryTests(unittest.TestCase):
    def test_mains_and_duplicates(self):
        rows = parse_history([{"date": "15/12/2026", "items": [
            {"timestampHour": "19:04", "icon": 31},
            {"timestampHour": "19:05", "icon": 32},
            {"timestampHour": "3:30", "icon": 37},
            {"timestampHour": "3:30", "icon": 37}]}])
        self.assertEqual(sum(rows.values()), 4)
        self.assertEqual(last_mains_event(rows), (datetime(2026, 12, 15, 19, 5), "restored"))

    def test_ambiguous_minute(self):
        rows = parse_history([{"date": "15/12/2026", "items": [
            {"timestampHour": "19:04", "icon": 31},
            {"timestampHour": "19:04", "icon": 32}]}])
        self.assertEqual(last_mains_event(rows)[1], "ambiguous")

    def test_missing_and_invalid(self):
        self.assertIsNone(last_mains_event(parse_history([])))
        with self.assertRaises(CloudError):
            parse_history([{"items": [{}]}])


class RetryTests(unittest.TestCase):
    def test_schedule_and_cap(self):
        retry = RetryBackoff()
        self.assertEqual([retry.next_delay() for _ in range(10)],
                         [5, 5, 10, 10, 15, 20, 30, 30, 30, 30])

    def test_reset_after_recovery(self):
        retry = RetryBackoff()
        for _ in range(10):
            retry.next_delay()
        retry.reset()
        self.assertEqual([retry.next_delay() for _ in range(3)], [5, 5, 10])


if __name__ == "__main__":
    unittest.main()
