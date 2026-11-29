"""Exercise the CLI with real Lean. Pass --slurm inside a multi-node batch job."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--lev", required=True, type=Path)
parser.add_argument("--slurm", action="store_true")
parser.add_argument("--native-driver", action="store_true", help="exercise compilation and reuse of the driver")
parser.add_argument("--pipeline-imports", action="store_true", help="exercise the 4.36 import scheduler")
parser.add_argument("--toolchain", help="exact Lean toolchain for the compatibility fixture")
parser.add_argument("--scratch", type=Path, help="shared directory when testing on Slurm")
parser.add_argument("--leaves", type=int, default=16, help="number of parallel Lean modules")
parser.add_argument("--lose-ack", action="store_true", help="drop a proxy acknowledgment after publication")
parser.add_argument("--lose-worker", action="store_true", help="kill a worker and verify bounded step recovery")
args = parser.parse_args()
if args.lose_worker and not args.slurm:
    parser.error("--lose-worker requires --slurm")
if args.leaves < 2:
    parser.error("--leaves must be at least 2")
lev = str(args.lev.resolve())
stable_pin = (Path(__file__).resolve().parents[1] / "benchmarks/lakefleet/lean-toolchain").read_text().strip()
toolchain = args.toolchain or stable_pin

with tempfile.TemporaryDirectory(prefix="lakefleet test ", dir=args.scratch) as tmp:
    root = Path(tmp)
    env = dict(os.environ, LEV_CACHE_DIR=str(root / "cache"), LAKE_ARTIFACT_CACHE="0",
               LAKE_NO_CACHE="1", ELAN_TOOLCHAIN=toolchain)
    if not args.slurm:
        # Exercise all worker/driver code using Unix sockets and two compiler
        # lanes. Only the resource manager is substituted for CI.
        fake = root / "srun"
        fake.write_text("""#!/bin/sh
set -eu
while [ "${1#--}" != "$1" ]; do shift; done
export SLURM_PROCID=0 SLURM_NTASKS=1
exec "$@"
""")
        fake.chmod(0o700)
        env.update(PATH=str(root) + os.pathsep + env["PATH"], SLURM_JOB_ID="fixture",
                   SLURM_JOB_NUM_NODES="1", SLURM_CPUS_PER_TASK="2")
    if args.lose_worker:
        real_srun = shutil.which("srun")
        if not real_srun:
            raise RuntimeError("srun is required")
        shim = root / "srun"
        shutil.copyfile(Path(__file__).resolve().parents[1] / "tests/fixtures/slurm-fault.py", shim)
        shim.chmod(0o700)
        receipt = root / "worker-loss"
        env.update(PATH=str(root) + os.pathsep + env["PATH"], LEV_TEST_SRUN=real_srun,
                   LEV_TEST_FAULT_RECEIPT=str(receipt))

    (root / "lean-toolchain").write_text(toolchain + "\n")
    postpone = toolchain == stable_pin
    library = "lean_lib Fleet"
    if postpone:
        library += " where\n  leanOptions := #[⟨`compiler.postponeCompile, true⟩]"
    config = f"""import Lake
open Lake DSL
package smoke
{library}
@[default_target] lean_exe smoke where
  root := `Main
"""
    (root / "lakefile.lean").write_text(config)
    (root / "Fleet").mkdir()
    leaves = ["Leaf" + str(i) for i in range(args.leaves)]
    for leaf in leaves:
        (root / "Fleet" / (leaf + ".lean")).write_text("module\npublic def " + leaf + " := 1\n")
    (root / "Fleet.lean").write_text("module\n" + "".join("public import Fleet." + m + "\n" for m in leaves))
    (root / "Main.lean").write_text('import Fleet\ndef main : IO Unit := IO.println Leaf0\n')

    def call(command, success=True):
        proc = subprocess.run(command, cwd=root, env=env, text=True, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, timeout=max(300, args.leaves * 4))
        if (proc.returncode == 0) != success:
            raise RuntimeError(str(command) + "\n" + proc.stdout)
        return proc.stdout

    fleet = [lev, "lakefleet", "build", "--trace"]
    if args.pipeline_imports:
        fleet.append("--pipeline-imports")
    if args.native_driver:
        fleet.append("--native-driver")
    lake = ["elan", "run", toolchain, "lake"]
    if toolchain != stable_pin:
        for flag in ("--pipeline-imports", "--native-driver"):
            error = call(fleet + [flag], success=False)
            assert stable_pin in error, error
    call(fleet + ["--jobs-per-node", "4294967295"], success=False)
    events = root / "events.jsonl"
    cold = call(fleet + ["--events", str(events), "--step-retries", "1"])
    stream = [json.loads(line) for line in events.read_text().splitlines()]
    enqueued = [e["action_id"] for e in stream if e["event_type"] == "enqueue"]
    completed = [e["action_id"] for e in stream if e["event_type"] == "terminal"]
    assert enqueued and sorted(enqueued) == sorted(completed)
    assert len(completed) == len(set(completed))
    assert stream[-1]["event_type"] == "step_end" and stream[-1]["exit_code"] == 0
    call(fleet + ["--events", str(events)], success=False)
    if args.lose_worker:
        assert cold.count("restarting from Lake traces") == 1, cold
        trace, timestamp = receipt.read_text().splitlines()
        assert (root / trace).stat().st_mtime_ns == int(timestamp), trace
        print("Injected worker loss: one restart, completed trace reused.", flush=True)
    if postpone:
        assert "] leanir [" in cold, cold
    counts = re.findall(r"lakefleet \[([^\]]+)\] (\d+) compiler actions", cold)
    print("cold compiler counts:", counts, flush=True)
    active = {host for host, count in counts if int(count)}
    assert len(active) >= (2 if args.slurm else 1), cold
    call(lake + ["--no-build", "build"])
    assert call([str(root / ".lake/build/bin/smoke")]).strip() == "1"
    if args.native_driver:
        assert next(e for e in stream if e["event_type"] == "lake_start")["driver_cache"] == "built"
        warm_events = root / "warm.jsonl"
        warm = call(fleet + ["--events", str(warm_events)])
        warm_stream = map(json.loads, warm_events.read_text().splitlines())
        assert next(e for e in warm_stream if e["event_type"] == "lake_start")["driver_cache"] == "hit"
    else:
        warm = call(fleet)
    assert "0 compiler actions" in warm and not re.search(r"\] (lean|leanir) \[", warm), warm

    unchanged = root / ".lake/build/lib/lean/Fleet/Leaf1.olean"
    original_time = unchanged.stat().st_mtime_ns
    source = root / "Fleet/Leaf0.lean"
    source.write_text("module\npublic def Leaf0 := 2\n")
    edit = call(fleet + ["--nodes", "1", "--jobs-per-node", "1", "--threads-per-job", "2"])
    assert "Leaf0.lean" in edit and "Leaf1.lean" not in edit, edit
    assert unchanged.stat().st_mtime_ns == original_time
    call(lake + ["--no-build", "build"])
    assert call([str(root / ".lake/build/bin/smoke")]).strip() == "2"

    source.write_text("module\npublic def Leaf0 : Nat := false\n")
    failed = call(fleet + ["--step-retries", "1", "--", "+Fleet.Leaf0"], success=False)
    assert "type mismatch" in failed.lower() and "restarting from Lake traces" not in failed, failed
    source.write_text("module\npublic import Lean\nrun_cmd do IO.sleep 4000\npublic def Leaf0 := 3\n")
    timeout = call(fleet + ["--action-timeout", "1", "--step-retries", "1", "--", "+Fleet.Leaf0"], success=False)
    assert "exceeded 1s" in timeout and "restarting from Lake traces" not in timeout, timeout
    source.write_text("module\npublic def Leaf0 := 3\n")
    call(lake + ["build"])
    reverse = call(fleet + ["--", "--no-build", "smoke"])
    assert "0 compiler actions" in reverse, reverse
    call(["git", "init", "-q"])
    (root / ".gitignore").write_text(".lake/\ncache/\nevents.jsonl\n")
    call(["git", "add", "Fleet", "Fleet.lean", "Main.lean", "lakefile.lean", "lean-toolchain", ".gitignore"])
    call(fleet + ["--guard-inputs", "--", "--no-build", "smoke"])
    call(fleet + ["--memory-per-job-mib", "4294967295"], success=False)
    source.write_text('module\npublic import Lean\nrun_cmd do\n  IO.FS.writeFile ".lake/entered" "1"\n  IO.sleep 2500\npublic def Leaf0 := 4\n')
    mutation = subprocess.Popen(fleet + ["--guard-inputs", "--", "+Fleet.Leaf0"], cwd=root, env=env,
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        until = time.monotonic() + 120
        while not (root / ".lake/entered").exists():
            if mutation.poll() is not None or time.monotonic() >= until:
                raise RuntimeError("compiler did not enter mutation fixture: " + str(mutation.poll()))
            time.sleep(0.03)
        source.write_text("module\npublic def Leaf0 := 5\n")
        output = mutation.communicate(timeout=120)[0]
        assert mutation.returncode and "changed" in output, output
    finally:
        if mutation.poll() is None:
            mutation.kill()
            mutation.wait()
    call(lake + ["--no-build", "build"], success=False)
    call(fleet)
    assert call([str(root / ".lake/build/bin/smoke")]).strip() == "5"
    if args.lose_ack:
        original = source.read_bytes()
        downstream_srun = shutil.which("srun", path=env["PATH"])
        fault_dir = root / "fault-bin"
        fault_dir.mkdir()
        shim = fault_dir / "srun"
        shutil.copyfile(Path(__file__).resolve().parents[1] / "tests/fixtures/slurm-ack.py", shim)
        shim.chmod(0o700)
        marker = root / ".lake/ack-lost"
        old_env = env.copy()
        env.update(PATH=str(fault_dir) + os.pathsep + env["PATH"], LEV_TEST_ACK_SRUN=downstream_srun,
                   LEV_TEST_ACK_MARKER=str(marker))
        source.write_text("module\npublic def Leaf0 := 9\n")
        call(fleet + ["--step-retries", "0", "--", "+Fleet.Leaf0"], success=False)
        env = old_env
        assert marker.is_file(), "test did not reach publication"
        source.write_bytes(original)
        call(lake + ["--no-build", "build"], success=False)
        call(lake + ["build"])
        assert call([str(root / ".lake/build/bin/smoke")]).strip() == "5"
        print("Lost publication acknowledgment: reverted source rebuilt correctly.", flush=True)
    assert not list((root / ".lake").glob("lev-lakefleet-*/"))
    print("Lakefleet cold, warm, edit, failure, recovery and native executable passed.")
