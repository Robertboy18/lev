"""Deterministic publication, generation and trace regression cases on a CPU node."""
import importlib.util
import json
from multiprocessing import Pipe
import queue
import threading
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
            extra = stage / "Other.olean"
            extra.write_bytes(b"unexpected")
            with self.assertRaisesRegex(ValueError, "unexpected compiler output"):
                fleet.validate_bundle([record, [0, extra.name, extra.stat().st_size, fleet.file_digest(extra)]],
                                      {dest: stage}, required[:1])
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

    def test_success_acknowledgment_lost_before_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            worker, router = Pipe()
            proxy, client = Pipe()
            pending = queue.Queue()
            pending.put(("action", client))
            pending.put(None)
            errors = []
            def route():
                try:
                    fleet.route(router, pending)
                except (EOFError, ConnectionError) as exc:
                    errors.append(exc)
            with patch.dict(os.environ, LEV_FLEET_EVENTS=str(path), LEV_FLEET_RUN_ID="fault"):
                fleet.emit("step_start")
                fleet.emit("enqueue", "action")
                thread = threading.Thread(target=route)
                thread.start()
                with worker, proxy:
                    worker.send_bytes(b'{"worker_id":"fixture"}')
                    proxy.send_bytes(json.dumps(["lean", [], tmp, {}, [], [], {}, {}, "A"]).encode())
                    proxy.send_bytes(b"")
                    self.assertTrue(worker.poll(5))
                    worker.recv_bytes()
                    self.assertEqual(worker.recv_bytes(), b"")
                    worker.send_bytes(b"s")
                    worker.send_bytes(b'r{"status_reason":"success","exit_code":0,"cpu_seconds":0,"peak_rss_bytes":1}')
                    worker.send_bytes(b"p[]")
                    self.assertTrue(proxy.poll(5))
                    self.assertEqual(proxy.recv_bytes(), b"p[]")
                thread.join(5)
                self.assertFalse(thread.is_alive())
                self.assertTrue(errors)
                fleet.finish_events(str(path), 1)
            result = analysis.reconcile(path)
            self.assertEqual(result["published_actions"], 0)
            self.assertEqual(result["terminal_reasons"], {"step_interrupted": 1})

    def test_worker_killed_while_writing_private_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            stage = root / "staging"
            stage.mkdir()
            final = root / "A.olean"
            final.write_bytes(b"previous")
            fake = root / "bin/lean"
            fake.write_text('#!/bin/sh\nprintf partial > "$1"\nkill -KILL $$\n')
            fake.chmod(0o700)
            request = json.dumps(["lean", [str(stage / "A.olean")], tmp, {}, [], [str(stage)], {}, {}, "A"]).encode()
            peer, caller = Pipe()
            with peer, caller, patch.dict(os.environ, LEV_FLEET_TIMEOUT="5", LEV_FLEET_TRACE="0"):
                caller.send_bytes(b"")
                fleet.compile_action(peer, root, 1, "fixture", request)
                frames = []
                while caller.poll():
                    frames.append(caller.recv_bytes())
            self.assertEqual(frames[-1], b"x137")
            self.assertFalse(any(f.startswith(b"p") for f in frames))
            self.assertEqual(final.read_bytes(), b"previous")
            self.assertEqual((stage / "A.olean").read_bytes(), b"partial")

    def test_missing_preparation_records_distinct_failed_trials(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "runs"
            cmd = ["python3", str(ROOT / "scripts/bench-lakefleet.py"), "run", "batteries", "--system", "stock",
                   "--mode", "cold", "--cpus", "1", "--out", str(out), "--store", str(Path(tmp) / "missing")]
            for _ in range(2):
                self.assertNotEqual(subprocess.run(cmd, capture_output=True).returncode, 0)
            records = [json.loads(p.read_bytes()) for p in out.glob("*/run.json")]
            self.assertEqual(len({r["run_id"] for r in records}), 2)
            self.assertTrue(all(r["terminal_status"] == "failed" and r["stage"] == "prepare" for r in records))
            self.assertTrue(all(r["target_spec"] == ["Batteries", "runLinter"] for r in records))

    def test_empty_event_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            path.touch()
            with self.assertRaisesRegex(ValueError, "incomplete"):
                analysis.reconcile(path)


if __name__ == "__main__":
    unittest.main()
