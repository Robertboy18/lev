"""Coverage evidence and cancellation tests for the closed candidate fixture."""
import importlib.util
from pathlib import Path
import sys
from threading import Event
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
from lakefleet_demand import Demand

spec = importlib.util.spec_from_file_location("candidates", SCRIPTS / "candidate-lakefleet.py")
candidates = importlib.util.module_from_spec(spec)
spec.loader.exec_module(candidates)


class CandidateContracts(unittest.TestCase):
    def test_coverage_requires_all_four_obligations(self):
        full = {k: {"status": "passed"} for k in candidates.REQUIRED}
        self.assertEqual(candidates.verdict(full), "accepted")
        for k in full:
            partial = full.copy()
            del partial[k]
            self.assertEqual(candidates.verdict(partial), "unknown")
        full["axioms"] = {"status": "rejected"}
        self.assertEqual(candidates.verdict(full), "rejected")

    def test_cancel_one_subscriber_preserves_the_other(self):
        service = Demand(1)
        release, entered = Event(), Event()
        def run(stop):
            entered.set()
            self.assertTrue(release.wait(5))
            return stop.is_set()
        try:
            a = service.request("a", "exact-key", run)
            b = service.request("b", "exact-key", run)
            self.assertTrue(entered.wait(5))
            self.assertIs(a, b)
            service.cancel("a")
            release.set()
            self.assertFalse(b.result(timeout=5))
            self.assertEqual(service.executions, 1)
        finally:
            release.set()
            service.close()

    def test_new_epoch_is_independent_of_late_completion(self):
        service = Demand(2)
        entered, release = Event(), Event()
        def obsolete(stop):
            entered.set()
            self.assertTrue(release.wait(5))
            return "canceled" if stop.is_set() else "incorrect"
        try:
            first = service.request("old", "key", obsolete)
            self.assertTrue(entered.wait(5))
            service.cancel("old")
            current = service.request("new", "key", lambda stop: "new result")
            self.assertEqual(current.result(timeout=5), "new result")
            release.set()
            self.assertEqual(first.result(timeout=5), "canceled")
            self.assertEqual(current.result(), "new result")
        finally:
            release.set()
            service.close()


if __name__ == "__main__":
    unittest.main()
