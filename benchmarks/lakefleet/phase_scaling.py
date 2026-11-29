"""Compare Lean's ordinary and pipelined schedulers in one existing CPU allocation.

The study directory contains a private pinned Mathlib checkout named project,
a Lev executable, and selection.json (the module names to rebuild). Dependencies
outside the selection are primed before timing. Retain the directory for receipts.
"""
import argparse
import collections
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import time

BENCH = Path(__file__).resolve().parent


def write_json(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def module_files(build, names):
    directories = collections.defaultdict(set)
    for name in names:
        parts = name.split(".")
        for prefix in ["lib/lean", "ir"]:
            directories[build / prefix / Path(*parts[:-1])].add(parts[-1])
    for directory, stems in directories.items():
        if directory.resolve() != directory:
            raise ValueError(f"unexpected symlink in build output path {directory}")
        if directory.exists():
            for p in directory.iterdir():
                if p.name.split(".", 1)[0] in stems and p.is_file():
                    yield p


def prepare(root, seed, imports, executable, prefixes):
    """Create a private copy of the inputs needed from an existing successful Mathlib build."""
    graph = json.loads(imports.read_bytes())
    if graph["schema"] != "lev.cli.inspect.imports/v2" or graph["data"]["warnings"]:
        raise ValueError("expected an unambiguous lev inspect imports --json graph")
    edges = graph["data"]["imports"]
    selected = sorted(name for name in edges if any(name.startswith(p + ".") for p in prefixes))
    if not selected:
        raise ValueError("no modules matched")
    pin = json.loads((BENCH / "projects.json").read_text())["projects"]["mathlib"]
    generation = runpy.run_path(str(BENCH.parents[1] / "scripts/bench-lakefleet.py"))["generation"]
    generation(seed, pin, pin["revision"])
    root.mkdir(parents=True, exist_ok=False)
    dst = root / "project"
    subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", seed, dst], check=True)
    subprocess.run(["git", "checkout", "-q", "--detach", pin["revision"]], cwd=dst, check=True)
    (dst / ".lake").mkdir(exist_ok=True)
    subprocess.run(
        ["rsync", "-a", str(seed / ".lake/packages") + "/", str(dst / ".lake/packages") + "/"], check=True
    )
    closure = set()
    todo = list(selected)
    while todo:
        n = todo.pop()
        if n not in closure:
            closure.add(n)
            todo.extend(edges.get(n, []))
    source_build = seed / ".lake/build"
    files = root / "input-files.txt"
    files.write_text(
        "".join(
            str(p.relative_to(seed)) + "\n"
            for p in module_files(source_build, sorted(n for n in closure if n.startswith("Mathlib.")))
        )
    )
    subprocess.run(
        ["rsync", "-a", "--files-from=" + str(files), str(seed) + "/", str(dst) + "/"], check=True
    )
    shutil.copy2(executable, root / "lev")
    generation(dst, pin, pin["revision"])
    write_json(root / "selection.json", selected)
    write_json(
        root / "imports.json",
        {
            "schema": graph["schema"],
            "data": {
                "warnings": [],
                "imports": {n: edges[n] for n in sorted(closure) if n in edges},
            },
        },
    )
    with (root / "headers.jsonl").open("w") as out:
        subprocess.run(
            ["lean", "--run", BENCH / "ImportHeaders.lean", *selected],
            cwd=dst,
            check=True,
            env=dict(os.environ, ELAN_TOOLCHAIN=pin["toolchain"]),
            stdout=out,
        )
    (root / "prepared").touch()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("study", type=Path)
    parser.add_argument("--slots", nargs="+", type=int, default=[4, 8])
    parser.add_argument("--prepare-from", type=Path, metavar="BUILT_MATHLIB")
    parser.add_argument("--imports", type=Path, help="lev inspect imports --json from the seed")
    parser.add_argument("--lev", type=Path)
    parser.add_argument(
        "--defer-list",
        type=Path,
        help="JSON array of selected modules to try with stock deferred compilation (default: all targets)",
    )
    parser.add_argument(
        "--prefixes",
        nargs="+",
        default=["Mathlib.LinearAlgebra.Matrix", "Mathlib.Combinatorics.SimpleGraph"],
    )
    args = parser.parse_args()
    root = args.study.resolve()
    if args.prepare_from:
        if not args.imports or not args.lev:
            parser.error("preparation requires --imports and --lev")
        prepare(root, args.prepare_from.resolve(), args.imports, args.lev, args.prefixes)
        return
    project = root / "project"
    build = project / ".lake/build"
    names = json.loads((root / "selection.json").read_text())
    if (
        not names
        or len(set(names)) != len(names)
        or any(not re.fullmatch(r"Mathlib(?:\.[a-zA-Z0-9_']+)+", n) for n in names)
    ):
        raise ValueError("invalid Mathlib target list")
    if build.resolve() != build or not (root / "prepared").exists():
        raise ValueError("expected a prepared private checkout")
    requested = json.loads(args.defer_list.read_bytes()) if args.defer_list else names
    if (
        not isinstance(requested, list)
        or not requested
        or any(not isinstance(n, str) or n not in names for n in requested)
        or len(set(requested)) != len(requested)
    ):
        raise ValueError("deferred candidates must be a nonempty unique subset of the selected targets")
    tc = (project / "lean-toolchain").read_text().strip()
    expected = json.loads((BENCH / "projects.json").read_text())["projects"]["mathlib"]
    pin = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=project, text=True).strip()
    if tc != expected["toolchain"] or pin != expected["revision"]:
        raise ValueError("study checkout differs from the pinned Mathlib and toolchain")
    env = dict(
        os.environ,
        PATH=str(Path.home() / ".elan/bin") + ":" + os.environ["PATH"],
        LEV_CACHE_DIR=str(root / "cache"),
        ELAN_TOOLCHAIN=tc,
        LAKE_NO_CACHE="1",
        LAKE_ARTIFACT_CACHE="0",
        LEAN_NUM_THREADS=os.environ["SLURM_CPUS_PER_TASK"],
    )
    nodes = int(env["SLURM_JOB_NUM_NODES"])
    if len(set(args.slots)) != len(args.slots) or not all(
        1 <= lanes <= int(env["SLURM_CPUS_PER_TASK"]) for lanes in args.slots
    ):
        raise ValueError("slot layouts must be distinct and fit the allocation")
    logs = root / "logs"
    logs.mkdir(exist_ok=False)
    cfg = project / "lakefile.lean"
    original = subprocess.check_output(["git", "show", "HEAD:lakefile.lean"], cwd=project)
    if cfg.read_bytes() != original:
        raise ValueError("private checkout has a modified lakefile")
    targets = ["+" + n + ":irArts" for n in names]
    lev = str(root / "lev")
    runtime = json.loads(subprocess.check_output([lev, "lakefleet", "runtime", "--json"], env=env))["data"]
    index = {
        "revision": pin,
        "toolchain": tc,
        "runtime": runtime,
        "lev_sha256": sha(root / "lev"),
        "allocation": {
            k: env.get(k) for k in ["SLURM_JOB_ID", "SLURM_JOB_NODELIST", "SLURM_CPUS_PER_TASK"]
        },
        "modules": names,
        "requested_deferred_modules": sorted(requested),
        "stock_exclusions": [],
        "runs": [],
    }

    def call(argv, name, required=True):
        with (logs / (name + ".log")).open("w") as log:
            t = time.monotonic()
            result = subprocess.run(argv, cwd=project, env=env, stdout=log, stderr=subprocess.STDOUT)
            duration = time.monotonic() - t
        if required:
            result.check_returncode()
        return duration, result.returncode

    def profile(active):
        data = original
        if active:
            globs = ",\n    ".join(".one `" + n for n in sorted(active))
            data += (
                "\nlean_lib FleetPhaseSubset where\n  roots := #[]\n  globs := #[\n    "
                + globs
                + "]\n  leanOptions := mathlibLeanOptions.push ⟨`compiler.postponeCompile, true⟩\n"
            ).encode()
        if cfg.read_bytes() != data:
            cfg.write_bytes(data)

    def fleet(lanes, mode):
        cmd = [
            lev,
            "lakefleet",
            "build",
            "--nodes",
            str(nodes),
            "--jobs-per-node",
            str(lanes),
            "--native-driver",
        ]
        if mode == "pipeline":
            cmd.append("--pipeline-imports")
        return cmd

    parts = ("olean", "olean.server", "olean.private", "ilean", "ir", "ir.sig", "c")
    suffixes = tuple("." + part for part in parts)
    required = {
        ("ir/" if part == "c" else "lib/lean/") + name.replace(".", "/") + "." + part
        for name in names
        for part in parts
    }

    def inventory():
        files = {
            str(p.relative_to(build)): sha(p)
            for p in module_files(build, names)
            if p.name.endswith(suffixes)
        }
        if set(files) != required:
            raise ValueError(f"unexpected stock output inventory: {sorted(set(files) ^ required)}")
        return files

    def reference(kind):
        # Stock must produce the reference in this checkout, even with a copied seed.
        for path in module_files(build, names):
            path.unlink()
        call(["lake", "build", *targets], "stock-" + kind)
        call(["lake", "--no-build", "build", *targets], "stock-" + kind + "-fresh")
        result = inventory()
        write_json(root / ("stock-" + kind + "-hashes.json"), result)
        return result

    def arm(label, mode, lanes, ref):
        for path in module_files(build, names):
            path.unlink()
        events = logs / (label + ".jsonl")
        duration, _ = call([*fleet(lanes, mode), "--events", str(events), "--", *targets], label)
        call(["lake", "--no-build", "build", *targets], label + "-fresh")
        result = inventory()
        if result != ref:
            mismatches = [k for k in ref.keys() | result.keys() if ref.get(k) != result.get(k)]
            write_json(logs / (label + "-mismatches.json"), sorted(mismatches))
            raise ValueError(f"{label} differs from stock in {len(mismatches)} compiler outputs")
        lines = [json.loads(s) for s in events.read_text().splitlines()]
        start = next(e for e in lines if e["event_type"] == "lake_start")
        if start["driver_cache"] != "hit":
            raise ValueError("timed build did not use a prewarmed coordinator")
        actions = [e for e in lines if e["event_type"] == "dispatch"]
        if not set(names).issubset(e["module"] for e in actions if e["action_kind"] == "lean"):
            raise ValueError("a selected module was not rebuilt")
        obs = {
            "arm": label,
            "mode": mode,
            "slots_per_node": lanes,
            "nodes": nodes,
            "seconds": duration,
            "output_files": len(result),
            "stock_equal": True,
            "stock_freshness": (logs / (label + "-fresh.log")).read_text().strip().splitlines()[-1],
            "worker_actions": dict(collections.Counter(e["worker_id"] for e in actions)),
            "action_kinds": dict(collections.Counter(e["action_kind"] for e in actions)),
        }
        index["runs"].append(obs)
        write_json(root / "study.json", index)
        print(label, round(duration, 2), obs["action_kinds"], flush=True)

    try:
        profile([])
        ref_default = reference("default")
        for mode in ["ordinary", "pipeline"]:
            call([*fleet(args.slots[0], mode), "--", "--help"], "prepare-" + mode)
        for slots in args.slots:
            arm("default-start-" + str(slots), "ordinary", slots, ref_default)
        active = set(requested)
        # Stock validation alone determines eligibility. Preserve every failure and
        # never use measured performance to select modules for the comparison.
        for attempt in range(len(requested) + 1):
            profile(active)
            label = "stock-eligibility-" + str(attempt)
            _, code = call(["lake", "build", *targets], label, required=False)
            if not code:
                break
            text = (logs / (label + ".log")).read_text()
            failed = set(re.findall(r"✖ [^\n]*?Building ([\w.']+):irArts\b", text)) & active
            if not failed:
                raise RuntimeError("stock preflight failed outside a deferred IR action: " + label)
            index["stock_exclusions"].append({"log": label, "modules": sorted(failed)})
            active -= failed
            write_json(root / "study.json", index)
        else:
            raise ValueError("stock preflight did not converge")
        if not active:
            raise ValueError("no stock-eligible deferred modules")
        index["deferred_modules"] = sorted(active)
        write_json(root / "study.json", index)
        ref_phase = reference("deferred")
        for pair in (0, 1):
            layouts = args.slots if pair == 0 else list(reversed(args.slots))
            for lanes in layouts:
                modes = (
                    ("ordinary", "pipeline")
                    if (pair + args.slots.index(lanes)) % 2 == 0
                    else ("pipeline", "ordinary")
                )
                for mode in modes:
                    arm(f"pair{pair + 1}-{lanes}-{mode}", mode, lanes, ref_phase)
        profile([])
        call(["lake", "build", *targets], "reset-default")
        for slots in reversed(args.slots):
            arm("default-end-" + str(slots), "ordinary", slots, ref_default)
    finally:
        profile([])


if __name__ == "__main__":
    main()
