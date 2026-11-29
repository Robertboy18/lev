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
    def test_native_driver_cache_checks_recipe_inputs_and_rebuilds_damaged_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "cache"
            (root / "bin").mkdir()
            (root / "lib/lean").mkdir(parents=True)
            source = root / "Build.lean"
            source.write_text("driver source")
            for name in ("bin/lean", "bin/leanc", "bin/clang", "lib/lean/libLake_shared.so",
                         "lib/lean/libleanshared.so"):
                (root / name).write_bytes(b"toolchain")
            def compile_mock(argv, *, cwd, env, check):
                if Path(argv[0]).name == "leanc":
                    (cwd / "driver").write_bytes((cwd / "Driver.lean").read_bytes())

            with patch.object(fleet, "SESSION", root), patch.dict(os.environ, LEV_FLEET_NATIVE_CACHE=str(cache)), \
                    patch.object(fleet.subprocess, "run", side_effect=compile_mock) as compile_driver:
                cmd, state = fleet.lake_command(root, ["+A"], {})
                self.assertEqual((cmd[1:], state), (["+A"], "built"))
                self.assertEqual(fleet.lake_command(root, ["+B"], {}), ([cmd[0], "+B"], "hit"))
                Path(cmd[0]).write_bytes(b"corrupt")
                self.assertEqual(fleet.lake_command(root, [], {}), ([cmd[0]], "built"))
                self.assertEqual(Path(cmd[0]).read_bytes(), source.read_bytes())
                source.write_text("changed driver")
                new, state = fleet.lake_command(root, [], {})
                self.assertEqual(state, "built")
                self.assertNotEqual(cmd[0], new[0])
                self.assertEqual(compile_driver.call_count, 6)

    def test_endpoint_refreshes_parent_after_a_negative_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            endpoint = [["node", 4321], "AF_INET", "abcd"]

            def refresh(directories):
                self.assertEqual(directories, [root])
                (root / "endpoint").write_text(json.dumps(endpoint))

            with patch.object(fleet, "refresh_directories", side_effect=refresh) as fence:
                self.assertEqual(fleet.wait_for_endpoint(root), endpoint)
                fence.assert_called_once()
                self.assertEqual(fleet.wait_for_endpoint(root), endpoint)
                fence.assert_called_once()

    def test_lake_starts_while_worker_connects(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            lean = root / "bin/lean"
            lean.write_text("#!/bin/sh\nexit 0\n")
            lean.chmod(0o700)
            launched = threading.Event()
            events = []
            lanes = []

            def observe(kind, *args, **fields):
                events.append(kind)
                if kind == "lake_start":
                    launched.set()

            def connect(endpoint):
                def run():
                    launched.wait(3)
                    fleet.worker(endpoint, root, 1)
                lane = threading.Thread(target=run)
                lane.start()
                lanes.append(lane)

            with patch.object(fleet, "SESSION", root), patch.object(fleet, "emit", observe):
                self.assertEqual(fleet.serve(root, root, 1, 1, 1, [], connect), 0)
                lanes[0].join(timeout=5)
            self.assertFalse(lanes[0].is_alive())
            self.assertLess(events.index("lake_start"), events.index("workers_ready"))
            self.assertTrue((root / "finished").exists())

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
