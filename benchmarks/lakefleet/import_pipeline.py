"""Replay one ordinary import across the deferred IR boundary in stable Lean 4.36."""

import argparse
import hashlib
import json
import os
import platform
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

TOOLCHAIN = "leanprover/lean4:v4.36.0"
CONSUMERS = {
    "B": ("public import Probe.A\npublic theorem result : answer = 42 := answer_eq\n"
          "public def twiceAnswer := answer + answer"),
    "Meta": "meta import Probe.A\n#eval answer",
    "All": "import all Probe.A\nexample : answer = 42 := answer_eq",
}
ELAB_OUTPUTS = ("olean", "olean.server", "olean.private", "ilean")


class Invocation(NamedTuple):
    start_ns: int
    end_ns: int
    process: subprocess.CompletedProcess


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def run_probe(root, pairs):
    env = dict(os.environ, ELAN_TOOLCHAIN=TOOLCHAIN, LAKE_NO_CACHE="1", LAKE_ARTIFACT_CACHE="0")
    bindir = Path(subprocess.check_output(["elan", "which", "lean"], cwd=root, env=env,
                                          text=True).strip()).parent
    source = root / "Probe"
    source.mkdir()
    (root / "lean-toolchain").write_text(TOOLCHAIN + "\n")
    (root / "lakefile.lean").write_text(
        "import Lake\nopen Lake DSL\npackage pipeline\nlean_lib Probe where\n"
        "  leanOptions := #[⟨`compiler.postponeCompile, true⟩]\n")
    (source / "A.lean").write_text("module\n@[expose] public def answer : Nat := 42\n"
                                   "public theorem answer_eq : answer = 42 := rfl\n")
    for name, contents in CONSUMERS.items():
        (source / f"{name}.lean").write_text(f"module\n{contents}\n")

    targets = ["+Probe.B:irArts", *(f"+Probe.{name}:olean" for name in CONSUMERS)]
    subprocess.run([bindir / "lake", "build", *targets], cwd=root, env=env, check=True,
                   stdout=subprocess.DEVNULL)
    build = root / ".lake/build"
    lib = build / "lib/lean/Probe"
    ir = build / "ir/Probe"
    env["LEAN_PATH"] = str(lib.parent)
    reference = {name: {ext: digest(lib / f"{name}.{ext}") for ext in ELAB_OUTPUTS}
                 for name in CONSUMERS}
    staged = root / "staged"
    staged.mkdir()
    products = {"ir": lib / "A.ir", "ir.sig": lib / "A.ir.sig", "c": ir / "A.c"}
    producer_hashes = {ext: digest(path) for ext, path in products.items()}
    b_code = {"ir": lib / "B.ir", "ir.sig": lib / "B.ir.sig", "c": ir / "B.c"}
    b_code_hashes = {ext: digest(path) for ext, path in b_code.items()}
    for path in [*products.values(), *b_code.values()]:
        path.unlink()

    def invoke(argv):
        start = time.monotonic_ns()
        result = subprocess.run(argv, cwd=root, env=env, text=True, capture_output=True, timeout=120)
        return Invocation(start, time.monotonic_ns(), result)

    def elaborate(name):
        for ext in ELAB_OUTPUTS:
            (lib / f"{name}.{ext}").unlink(missing_ok=True)
        return invoke([bindir / "lean", source / f"{name}.lean", "-o", lib / f"{name}.olean",
                       "-i", lib / f"{name}.ilean", "--setup", ir / f"{name}.setup.json", "--json"])

    def verify(name, run):
        result = run.process
        if result.returncode:
            raise RuntimeError(result.stdout + result.stderr)
        for ext, expected in reference[name].items():
            if digest(lib / f"{name}.{ext}") != expected:
                raise RuntimeError(f"{name}.{ext} differs from stock Lake")

    producer_cmd = [bindir / "leanir", ir / "A.irsetup.json", staged / "A.ir", staged / "A.c"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        producer = pool.submit(invoke, producer_cmd)
        importer_run = elaborate("B")
        producer_run = producer.result()
    verify("B", importer_run)
    if producer_run.process.returncode:
        raise RuntimeError(producer_run.process.stdout + producer_run.process.stderr)
    for ext, expected in producer_hashes.items():
        if digest(staged / f"A.{ext}") != expected:
            raise RuntimeError(f"Staged A.{ext} differs from stock Lake")

    # Test the public interface on its own, after the producer no longer needs its private data.
    sidecars = [lib / ("A." + ext) for ext in ("olean.server", "olean.private", "ilean")]
    for path in sidecars:
        path.rename(staged / path.name)
    verify("B", elaborate("B"))
    for path in sidecars:
        (staged / path.name).rename(path)

    def compile_b(setup):
        for path in b_code.values():
            path.unlink(missing_ok=True)
        return invoke([bindir / "leanir", setup, b_code["ir"], b_code["c"]]).process

    stock_ir_setup = ir / "B.irsetup.json"
    missing = compile_b(stock_ir_setup)
    if missing.returncode == 0 or "A.ir" not in missing.stdout + missing.stderr:
        raise RuntimeError("Expected B code generation to require A IR signatures: " +
                           missing.stdout + missing.stderr)

    controls = {}
    for name in ("Meta", "All"):
        result = elaborate(name).process
        diagnostics = result.stdout + result.stderr
        if not result.returncode or "A.ir" not in diagnostics:
            raise RuntimeError(f"Expected a missing IR diagnostic for {name}: {diagnostics}")
        controls[name] = "rejected with missing IR"
    # Publish the signature by itself. Full IR is still absent from the consumer's search path.
    (staged / "A.ir.sig").rename(products["ir.sig"])
    stock_result = compile_b(stock_ir_setup)
    if not stock_result.returncode or "A.ir" not in stock_result.stdout + stock_result.stderr:
        raise RuntimeError("Expected the stock setup to open the full IR path")
    setup = json.loads(stock_ir_setup.read_text())
    parts = setup["importArts"]["Probe.A"]
    if parts[1] != [str(products["ir.sig"]), str(products["ir"])]:
        raise RuntimeError(f"Unexpected stock setup: {parts}")
    parts[1] = [str(products["ir.sig"])]
    sig_only_setup = staged / "B.signature.setup.json"
    sig_only_setup.write_text(json.dumps(setup))
    result = compile_b(sig_only_setup)
    if result.returncode:
        raise RuntimeError(result.stdout + result.stderr)
    for ext, path in b_code.items():
        if digest(path) != b_code_hashes[ext]:
            raise RuntimeError(f"B.{ext} differs with only A's IR signature available")
    for ext in ("ir", "c"):
        (staged / f"A.{ext}").rename(products[ext])
    for name in controls:
        verify(name, elaborate(name))

    # Both arms create and publish the same seven outputs. Keep hashing outside the timed window.
    def time_arm(pipeline):
        for path in products.values():
            path.unlink(missing_ok=True)
        start = time.monotonic_ns()
        if pipeline:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(invoke, producer_cmd)
                b = elaborate("B")
                a = pending.result()
        else:
            a = invoke(producer_cmd)
        if a.process.returncode:
            raise RuntimeError(a.process.stdout + a.process.stderr)
        for ext, path in products.items():
            (staged / f"A.{ext}").rename(path)
        if not pipeline:
            b = elaborate("B")
        elapsed = time.monotonic_ns() - start
        verify("B", b)
        for ext, path in products.items():
            if digest(path) != producer_hashes[ext]:
                raise RuntimeError(f"Timed A.{ext} differs from stock Lake")
        return round(elapsed / 1e6, 1)

    timings = []
    for i in range(pairs):
        order = ("serial", "pipeline") if i % 2 == 0 else ("pipeline", "serial")
        timings.append({arm: time_arm(arm == "pipeline") for arm in order})

    overlap = min(producer_run.end_ns, importer_run.end_ns) - max(producer_run.start_ns, importer_run.start_ns)
    return {"lean": subprocess.check_output([bindir / "lean", "--version"], text=True).strip(),
            "node": platform.node(), "slurm_job": os.environ.get("SLURM_JOB_ID"),
            "slurm_cpus_per_task": os.environ.get("SLURM_CPUS_PER_TASK"),
            "paired_action_window_ms": timings,
            "process_overlap_ms": round(max(0, overlap) / 1e6, 1),
            "B_matches_stock": list(ELAB_OUTPUTS), "A_matches_stock": list(products),
            "B_elaborates_with_public_olean_only": True,
            "B_codegen_stock_setup_without_full_IR": "rejected with missing IR",
            "B_codegen_signature_only_setup_matches_stock": list(b_code),
            "before_IR_publication": controls, "after_IR_publication_match_stock": list(controls)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=0, help="timed serial/pipeline pairs")
    args = parser.parse_args()
    if args.pairs < 0:
        parser.error("--pairs must be nonnegative")
    with tempfile.TemporaryDirectory(prefix="lakefleet-import-") as tmp:
        print(json.dumps(run_probe(Path(tmp).resolve(), args.pairs), indent=2))
