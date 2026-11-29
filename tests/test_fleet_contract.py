"""Deterministic publication, generation and trace regression cases on a CPU node."""
import importlib.util
from contextlib import redirect_stdout
import io
import json
from multiprocessing import Pipe
import queue
import threading
import os
from pathlib import Path
from types import SimpleNamespace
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
bench = module("bench", "scripts/bench-lakefleet.py")


class Contract(unittest.TestCase):
    def test_shared_allocation_runs_only_steps_and_validates_the_entire_matrix(self):
        args = SimpleNamespace(job_id="42", execute=True)
        cases = [("stock", 1, 2, ["stock"]), ("fleet", 2, 4, ["fleet"])]
        envelope = ("JobState=RUNNING NumNodes=2 CPUs/Task=N/A MinCPUsNode=1 NodeList=n[1-2] "
                    "Nodes=n1 CPU_IDs=0-1,3,7 Nodes=n2 CPU_IDs=4-7")
        with patch.object(bench, "experiment_runs", return_value=cases), \
                patch.object(bench, "capture", return_value=envelope), \
                patch.object(bench.subprocess, "run") as run, redirect_stdout(io.StringIO()):
            bench.within_allocation(args)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual([c[-1] for c in commands], ["stock", "fleet"])
            for command in commands:
                self.assertEqual(command[:2], ["srun", "--jobid=42"])
                self.assertIn("SLURM_JOB_NODELIST=n[1-2]", command)
            cases.append(("fleet", 3, 1, ["too-large"]))
            run.reset_mock()
            with self.assertRaisesRegex(ValueError, "exceeds"):
                bench.within_allocation(args)
            run.assert_not_called()

    def test_shared_allocation_cost_is_printed_once(self):
        row = dict(job="42", shared_allocation=True, shared_allocation_cpu_seconds=900,
                   status="failed", checks=[], reason="control")
        out = io.StringIO()
        with patch.object(analysis, "read", return_value=[dict(row, run_id=k) for k in ("a", "b")]), \
                redirect_stdout(out):
            analysis.report(None)
        self.assertEqual(out.getvalue().count("900 allocated CPU-seconds"), 1)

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

    def test_phase_overlap_counts_edges_and_unions_wall_intervals(self):
        rows = []

        def event(t, kind, action=None, **fields):
            rows.append(dict(schema_version=1, attempt_id="one", run_id="r", clock_domain="coord",
                             monotonic_ns=t * 10**9, event_type=kind, action_id=action, **fields))

        def compiled(name, tool, host, start, end):
            key = name + tool
            event(start - 2, "enqueue", key)
            event(start - 1, "dispatch", key, worker_id=host, action_kind=tool, module=name)
            event(start, "worker_start", key)
            event(end, "process_exit", key, status_reason="success", cpu_seconds=1, peak_rss_bytes=100)
            event(end + 1, "staged", key, bytes_written=50, output_manifest_digest=key)
            event(end + 2, "published", key, output_manifest_digest=key)
            event(end + 3, "terminal", key, status_reason="success", setup_bytes=30)

        event(0, "step_start", slots=3)
        compiled("A", "lean", "one", 3, 7)
        compiled("A", "leanir", "one", 15, 30)
        compiled("B", "lean", "two", 20, 29)
        compiled("C", "lean", "one", 22, 33)
        event(40, "step_end", exit_code=0)
        graph = {"schema":"lev.cli.inspect.imports/v2", "data":{"warnings":[], "imports":{
            "A":[], "B":["A"], "C":["A"]}}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            path.write_text("".join(json.dumps(row) + "\n" for row in sorted(rows, key=lambda x:x["monotonic_ns"])))
            profile = analysis.phase_profile(path, graph)
            rows[-1]["clock_domain"] = "another-rank"
            path.write_text("".join(json.dumps(row) + "\n" for row in sorted(rows, key=lambda x:x["monotonic_ns"])))
            with self.assertRaisesRegex(ValueError, "one clock"):
                analysis.phase_profile(path, graph)
            event(38, "lake_exit", exit_code=0)
            path.write_text("".join(json.dumps(row) + "\n" for row in sorted(rows, key=lambda x:x["monotonic_ns"])))
            other_host = analysis.phase_profile(path, graph)
            self.assertEqual((other_host["observation_window_end"], other_host["step_seconds"]), ("lake_exit", 38))
        self.assertEqual(profile["early_consumers"], 2)
        self.assertEqual(profile["cross_host_simultaneous_edges"], 1)
        self.assertEqual(profile["wall_seconds_with_related_compilers_overlapping"], 10)
        self.assertAlmostEqual(profile["mean_busy_compiler_slots"], 39 / 40)

    def test_modeled_phase_edges_preserve_meta_and_codegen_dependencies(self):
        def action(duration):
            return {"worker_start":0, "process_exit":duration * 10**9}
        elabs = {"A":action(1), "B":action(6)}
        irs = {"A":action(8), "B":action(1)}
        imports = {"A":[], "B":["A"]}
        edge = {"module":"A", "meta":False, "all":False}
        headers = [{"module":"A", "isModule":True, "imports":[]},
                   {"module":"B", "isModule":True, "imports":[edge]}]
        ordinary = analysis.phase_bounds(elabs, irs, imports, headers, 2)
        self.assertEqual(ordinary["ordinary_span_seconds"], 16)
        self.assertEqual(ordinary["relaxed_public_span_seconds"], 10)
        self.assertEqual(ordinary["participating_deferred_modules"], ["A", "B"])
        edge["meta"] = True
        strong = analysis.phase_bounds(elabs, irs, imports, headers, 2)
        self.assertEqual(strong["relaxed_public_span_seconds"], 16)
        self.assertEqual(strong["deferred_modules_outside_candidate_edges"], ["A", "B"])

    def test_empty_event_file_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            path.touch()
            with self.assertRaisesRegex(ValueError, "incomplete"):
                analysis.reconcile(path)


if __name__ == "__main__":
    unittest.main()
