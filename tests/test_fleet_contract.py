"""Deterministic publication, generation and trace regression cases on a CPU node."""
import importlib.util
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


fleet = module("fleet", "lean/lakefleet/fleet.py")
analysis = module("analysis", "scripts/analyze-lakefleet.py")


class Contract(unittest.TestCase):
    def test_complete_bundle_before_first_rename(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stage, dest = root / "stage", root / "dest"
            stage.mkdir()
            dest.mkdir()
            output = stage / "A.olean"
            output.write_bytes(b"expected")
            record = [0, output.name, 8, fleet.file_digest(output)]
            required = [(0, "A.olean"), (0, "A.ilean")]
            with self.assertRaisesRegex(ValueError, "all requested"):
                fleet.validate_bundle([record], {dest: stage}, required)
            with self.assertRaisesRegex(ValueError, "duplicate"):
                fleet.validate_bundle([record, record], {dest: stage}, required)
            output.write_bytes(b"modified")
            with self.assertRaisesRegex(ValueError, "invalid staged"):
                fleet.validate_bundle([record], {dest: stage}, required[:1])
            self.assertEqual(list(dest.iterdir()), [])

    def test_edit_and_revert_from_outside(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", tmp], check=True)
            source = root / "Example.lean"
            source.write_text("def x := 1\n")
            subprocess.run(["git", "add", "Example.lean"], cwd=root, check=True)
            with patch.object(Path, "cwd", return_value=root):
                initial = fleet.snapshot([])
                source.write_text("def x := 2\n")
                self.assertNotEqual(initial, fleet.snapshot([]))
                source.write_text("def x := 1\n")
                self.assertNotEqual(initial, fleet.snapshot([]))

    def test_abandoned_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            with patch.dict(os.environ, LEV_FLEET_EVENTS=str(path), LEV_FLEET_RUN_ID="run"):
                fleet.emit("step_start")
                fleet.emit("enqueue", "action")
                fleet.emit("dispatch", "action", action_kind="lean", worker_id="worker")
                fleet.finish_events(str(path), 1)
            result = analysis.reconcile(path)
            self.assertEqual(result["terminal_reasons"], {"step_interrupted": 1})
            lines = path.read_text().splitlines()
            path.write_text("\n".join(lines[:-2] + lines[-1:]) + "\n")
            with self.assertRaisesRegex(ValueError, "outstanding"):
                analysis.reconcile(path)

    def test_empty_event_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            path.touch()
            with self.assertRaisesRegex(ValueError, "incomplete"):
                analysis.reconcile(path)


if __name__ == "__main__":
    unittest.main()
