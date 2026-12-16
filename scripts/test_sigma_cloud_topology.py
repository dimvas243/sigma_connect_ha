"""Offline regression tests for cloud topology discovery."""
from pathlib import Path
import sys
import types
import unittest

package = types.ModuleType("sigma_cloud_topology_test")
package.__path__ = [str(Path(__file__).resolve().parents[1] /
                        "custom_components" / "sigma_connect_ha")]
sys.modules[package.__name__] = package
from sigma_cloud_topology_test.cloud_state import CloudState, StateError
from sigma_cloud_topology_test.cloud_discovery import discover_topology


def zone(id_, name=None):
    return {"id": id_, "name": name, "state": "1"}


def panel(serial, name=None):
    return {"serial_number": serial, "name": name, "status": 1,
            "sections": [{"id": "1", "name": "First", "zones": [zone("4", "Label"), zone("8")]},
                         {"id": "2", "name": "Second", "zones": [zone(4, "Other label")]}]}


class TopologyTests(unittest.TestCase):
    def setUp(self):
        self.cache = CloudState()
        self.cache.replace([panel("A", "Alpha"), panel("B", "Beta")])

    def test_names_and_distinct_counts(self):
        a, b = discover_topology(self.cache)
        self.assertEqual((a.serial, a.name, a.zone_count), ("A", "Alpha", 2))
        self.assertEqual((b.serial, b.name, b.zone_count), ("B", "Beta", 2))
        self.assertEqual(a.partitions[0].name, "First")
        self.assertEqual(a.partitions[0].zones[0].name, "Label")
        self.assertEqual(a.partitions[1].zones[0].name, "Other label")

    def test_shared_membership_and_missing_name(self):
        a = discover_topology(self.cache)[0]
        self.assertEqual(a.partitions[0].zones[0].partition_ids, ("1", "2"))
        self.assertTrue(a.partitions[1].zones[0].shared)
        self.assertFalse(a.partitions[0].zones[1].shared)
        self.assertEqual(a.partitions[0].zones[1].name, "Zone 8")

    def test_no_cross_panel_membership(self):
        self.cache.replace([{"serial_number": "A", "status": 1,
                             "sections": [{"id": "1", "zones": [zone("4")]}]},
                            {"serial_number": "B", "status": 1,
                             "sections": [{"id": "2", "zones": [zone("4")]}]}])
        for p in discover_topology(self.cache):
            self.assertFalse(p.partitions[0].zones[0].shared)

    def test_pending_panel_does_not_expose_entities(self):
        p = panel("A")
        p["status"] = 2
        self.cache.replace([p])
        a = discover_topology(self.cache)[0]
        self.assertEqual(a.registration, "pending")
        self.assertEqual(a.partitions, ())
        self.assertEqual(a.zone_count, 0)

    def test_push_does_not_change_topology(self):
        before = discover_topology(self.cache)
        self.cache.apply({"serial_number": "A", "changes": {"sections": [
            {"id": "1", "zones": [{"id": "4", "state": "2"}]}]}})
        self.assertEqual(discover_topology(self.cache), before)

    def test_duplicate_zone_in_same_partition_rejected(self):
        p = panel("A")
        p["sections"][0]["zones"].append(zone(4))
        with self.assertRaises(StateError):
            self.cache.replace([p])

    def test_fresh_snapshot_updates_names(self):
        p = panel("A")
        p["sections"][0]["zones"][0]["name"] = "New name"
        self.cache.replace([p])
        self.assertEqual(discover_topology(self.cache)[0].partitions[0].zones[0].name, "New name")


if __name__ == "__main__":
    unittest.main()
