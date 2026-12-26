import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "remote_control_main", ROOT / "data/plugins/remote-control/main.py")
assert _spec is not None and _spec.loader is not None
rc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rc)


def _agents():
    return {
        "w1": {"id": "w1", "role": "worker", "parent_id": "c1", "status": "done",
               "rounds": 2, "created_at": "2026-12-26 23:42:00", "model": "m1"},
        "c1": {"id": "c1", "role": "coordinator", "parent_id": "A", "status": "running",
               "rounds": 3, "created_at": "2026-12-26 23:41:00"},
        "w2": {"id": "w2", "role": "worker", "parent_id": "c1", "status": "error",
               "rounds": 5, "created_at": "2026-12-26 23:43:00"},
        "v1": {"id": "v1", "role": "reviewer", "parent_id": "A", "status": "queued",
               "rounds": 0, "created_at": "2026-12-26 23:44:00"},
    }


class OrderAgentsTest(unittest.TestCase):
    def test_preorder_and_depth(self):
        ordered = rc._bee_order_agents(_agents())
        self.assertEqual([a["id"] for a in ordered], ["c1", "w1", "w2", "v1"])
        self.assertEqual([a["depth"] for a in ordered], [0, 1, 1, 0])

    def test_missing_parent_and_cycle_do_not_drop(self):
        agents = {
            "x": {"id": "x", "role": "worker", "parent_id": "ghost", "status": "running"},
            "y": {"id": "y", "role": "worker", "parent_id": "z", "status": "running"},
            "z": {"id": "z", "role": "worker", "parent_id": "y", "status": "running"},
        }
        ordered = rc._bee_order_agents(agents)
        self.assertEqual(sorted(a["id"] for a in ordered), ["x", "y", "z"])


class CountsAndSummaryTest(unittest.TestCase):
    def test_counts(self):
        agents = list(_agents().values())
        counts = rc._bee_counts(agents, [{"open": True}, {"open": False}],
                                 [{}] * 3, [{}] * 7)
        self.assertEqual(counts, {"agents": 4, "running": 2, "done": 1, "failed": 1,
                                  "open_escalations": 1, "board": 3, "messages": 7})

    def test_summary_signature_fields(self):
        snap = {
            "active": True, "paused": False, "agents": _agents(),
            "escalations": {"e1": {"status": "open"}, "e2": {"status": "resolved"}},
            "board": [{}] * 2, "messages": [{}] * 4, "correction_rounds": 1,
        }
        summary = rc._bee_summary(snap)
        self.assertEqual(summary["running"], 2)
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["escalations"], 1)
        self.assertEqual(summary["messages"], 4)
        self.assertEqual(summary["rounds_sum"], 10)
        snap["agents"]["c1"]["rounds"] = 4
        self.assertNotEqual(rc._bee_summary(snap)["rounds_sum"], summary["rounds_sum"])


class LiveTest(unittest.TestCase):
    def test_live_tail_and_tools_cap(self):
        streams = {"c1": {"phase": "审接口", "text": "x" * 2000,
                          "tools": [f"t{i}" for i in range(8)]}}
        live = rc._bee_live_for(streams, "c1")
        self.assertEqual(live["phase"], "审接口")
        self.assertEqual(len(live["text_tail"]), 1200)
        self.assertEqual(live["tools"], ["t4", "t5", "t6", "t7"])

    def test_live_missing(self):
        self.assertIsNone(rc._bee_live_for(None, "c1"))
        self.assertIsNone(rc._bee_live_for({}, "c1"))
        self.assertIsNone(rc._bee_live_for({"c1": "bad"}, "c1"))


if __name__ == "__main__":
    unittest.main()
