#!/usr/bin/env python3
"""Reproduce pinned Lake builds. Preparation, timed builds and validation are separate."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import socket
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "benchmarks/lakefleet"
GIT = ["git", "-c", "advice.detachedHead=false"]
MODES = ("cold", "warm", "edit", "cached_dependencies", "remote_restore")


def save(path, value):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    tmp.replace(path)


def read(path):
    return json.loads(path.read_bytes())


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def identity(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def capture(args, cwd=None, env=None):
    return subprocess.check_output(args, cwd=cwd, env=env, text=True).strip()


def config(path):
    data = read(path)
    if data.get("schema_version") != 1:
        raise ValueError(f"unsupported schema in {path}")
    return data


def project(name, manifest=None):
    p = config(manifest or CONFIG / "projects.json")["projects"][name]
    if p["toolchain"] != "leanprover/lean4:v4.36.0":
        raise ValueError("the benchmark cohort is pinned to Lean 4.36.0")
    for pin in [p["revision"], p.get("edit_base", p["revision"])]:
        if not re.fullmatch("[0-9a-f]{40}", pin):
            raise ValueError(f"unresolved revision {pin}")
    return p


def command(argv, cwd, log, env=None):
    with log.open("a") as file:
        print("$ " + shlex.join(list(map(str, argv))), file=file, flush=True)
        subprocess.run(argv, cwd=cwd, env=env, stdout=file, stderr=subprocess.STDOUT, check=True)


def mirror(store, url, revisions, log):
    key = identity(url)
    path = store / key
    if not path.exists():
        command([*GIT, "init", "--bare", path], store, log)
    for rev in revisions:
        if subprocess.run([*GIT, "cat-file", "-e", rev + "^{commit}"], cwd=path,
                          stderr=subprocess.DEVNULL).returncode:
            command([*GIT, "fetch", "--no-tags", "--depth=1", url, rev], path, log)
        command([*GIT, "update-ref", "refs/heads/pin-" + rev, rev], path, log)
    return path


def packages(manifest):
    entries = manifest.get("packages", [])
    for dep in entries:
        if dep.get("type") != "git" or not re.fullmatch("[0-9a-f]{40}", dep.get("rev", "")):
            raise ValueError(f"unsupported non-pinned dependency {dep['name']}")
        name = dep["name"]
        if name in ("", ".", "..") or Path(name).name != name:
            raise ValueError(f"invalid package directory {name!r}")
    return entries


def prepare(a):
    import fcntl
    p = project(a.project, a.projects)
    a.store.mkdir(parents=True, exist_ok=True)
    # Multiple Slurm jobs may prepare the same content concurrently.
    with (a.store / "prepare.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        log = a.store / ("prepare-" + uuid.uuid4().hex + ".log")
        pins = [p["revision"]] + ([p["edit_base"]] if "edit_base" in p else [])
        patch = p.get("edit_patch", {})
        repo = mirror(a.store, p["repository"], pins + ([patch["parent"], patch["commit"]] if patch else []), log)
        for rev in pins:
            actual = capture([*GIT, "show", rev + ":lean-toolchain"], repo)
            if actual != p["toolchain"]:
                raise ValueError(f"pin declares {actual}, expected {p['toolchain']}")
            manifest = json.loads(capture([*GIT, "show", rev + ":lake-manifest.json"], repo))
            for dep in packages(manifest):
                mirror(a.store, dep["url"], [dep["rev"]], log)
        print(log)


def checkout(store, url, revision, dest, log):
    command([*GIT, "clone", "-q", "--no-hardlinks", "--no-checkout", store / identity(url), dest],
            dest.parent, log)
    command([*GIT, "remote", "set-url", "origin", url], dest, log)
    command([*GIT, "checkout", "--detach", "-q", revision], dest, log)
    if capture([*GIT, "rev-parse", "HEAD"], dest) != revision:
        raise ValueError("checkout pin mismatch")


def package_dir(work, manifest):
    directory = (work / manifest.get("packagesDir", ".lake/packages")).resolve()
    if work not in directory.parents:
        raise ValueError("package directory outside private worktree")
    return directory


def generation(work, p, expected_rev):
    manifest = read(work / "lake-manifest.json")
    deps = packages(manifest)
    locations = [(work, expected_rev)] + [
        (package_dir(work, manifest) / dep["name"], dep["rev"]) for dep in deps]
    for repo, rev in locations:
        if capture([*GIT, "rev-parse", "HEAD"], repo) != rev or capture(
                [*GIT, "status", "--porcelain", "--untracked-files=all"], repo):
            raise ValueError(f"input generation changed under {repo}")
    if (work / "lean-toolchain").read_text().strip() != p["toolchain"]:
        raise ValueError("toolchain mismatch")
    return {"revision": expected_rev, "toolchain": p["toolchain"],
            "dependency_manifest_digest": digest(work / "lake-manifest.json"),
            "dependency_revisions": {dep["name"]: dep["rev"] for dep in deps}}


def artifacts(work):
    # Preserve exact bytes, including machine/path-dependent output.
    directory = work / ".lake/build"
    if not directory.is_dir():
        raise ValueError(f"missing build root {directory}")
    return {f.relative_to(directory).as_posix(): digest(f)
            for f in sorted(directory.rglob("*")) if f.is_file()}


def run(a):
    a.out.mkdir(parents=True, exist_ok=True)
    rid = uuid.uuid4().hex
    trial = a.out / rid
    trial.mkdir(mode=0o700)
    work = trial / "workspace"
    log = trial / "prepare.log"
    record = {"schema_version": 1, "run_id": rid, "project_id": a.project, "system_variant": a.system,
              "cache_policy": a.mode, "stage": "prepare", "terminal_status": "incomplete",
              "stage_durations_seconds": {}, "hostname": socket.gethostname(),
              "start_time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "slurm_job_id": os.getenv("SLURM_JOB_ID"), "slurm_nodelist": os.getenv("SLURM_JOB_NODELIST"),
              "requested_nodes": a.nodes, "cpus_per_node": a.cpus, "threads_per_job": a.threads,
              "telemetry": a.events, "runner_sha256": digest(Path(__file__)), "raw_logs": ["prepare.log"]}
    save(trial / "run.json", record)
    print(trial, flush=True)
    try:
        p = project(a.project, a.projects)
        save(trial / "project.json", p)
        record["project_manifest_digest"] = identity(p)
        record.update(target_spec=p["targets"], checks=p["checks"], toolchain_name=p["toolchain"],
                      repository_revision=p["revision"], lakefleet_revision=capture([*GIT, "rev-parse", "HEAD"], ROOT))
        if a.nodes < 1 or a.cpus < 1 or a.threads < 1 or a.threads > a.cpus:
            raise ValueError("invalid resource request")
        if a.events and a.system != "fleet":
            raise ValueError("action telemetry requires Fleet")
        if a.system == "stock" and a.nodes != 1:
            raise ValueError("stock Lake uses one node")
        if a.system == "fleet" and not os.getenv("SLURM_JOB_ID"):
            raise ValueError("fleet requires an allocation")
        if os.getenv("SLURM_JOB_ID") and (a.nodes > int(os.environ["SLURM_JOB_NUM_NODES"]) or
                a.cpus > int(os.getenv("SLURM_CPUS_PER_TASK", "1"))):
            raise ValueError("requested resources exceed allocation")
        if a.mode == "edit" and not (p.get("edit_base") or p.get("edit_patch")):
            raise ValueError("manifest lacks a compatible edit_base")
        base = p.get("edit_base", p["revision"]) if a.mode == "edit" else p["revision"]
        checkout(a.store, p["repository"], base, work, log)
        manifest = read(work / "lake-manifest.json")
        deps = packages(manifest)
        dest = package_dir(work, manifest)
        for dep in deps:
            dest.mkdir(parents=True, exist_ok=True)
            checkout(a.store, dep["url"], dep["rev"], dest / dep["name"], log)
        generation(work, p, base)
        env = {**os.environ, "ELAN_TOOLCHAIN": p["toolchain"], "LEAN_NUM_THREADS": str(a.cpus),
               "LAKE_ARTIFACT_CACHE": "1" if a.mode == "remote_restore" else "0",
               "LAKE_NO_CACHE": "0" if a.mode == "remote_restore" else "1",
               "LAKE_RESTORE_ARTIFACTS": "1", "LAKE_CACHE_DIR": str(trial / "lake-cache"), "LEV_CACHE_DIR": str(trial / "lev-cache")}
        for name in ("LEAN_PATH", "LEAN_SRC_PATH", "LEAN_SYSROOT", "LAKE_PACKAGES_DIR", "LAKE_OVERRIDE_LEAN"):
            if name in env:
                raise ValueError(f"unset {name} before a controlled run")
        toolroot = Path(capture(["elan", "which", "lean"], work, env)).parent
        lake = toolroot / "lake"
        binaries = {name: toolroot / name for name in ["lake", "lean", "leanir", "clang"]}
        binaries["libLake_shared"] = toolroot.parent / "lib/lean/libLake_shared.so"
        if a.system == "fleet":
            if not a.lev or not Path(a.lev).is_file():
                raise ValueError("supply a built lev binary with --lev")
            # Copy the executable through one open file description so a new cargo build
            # replacing the source during preparation cannot change the executable measured.
            pinned_lev = trial / "lev"
            shutil.copy2(a.lev, pinned_lev)
            binaries["lev"] = pinned_lev
        record["binary_digests"] = {key: digest(path) for key, path in binaries.items()}
        record["toolchain_version"] = capture([toolroot / "lean", "--version"], work, env)
        record["original_lev_path"] = str(a.lev) if a.system == "fleet" else None
        command([lake, "--help"], work, trial / "lake-help.log", env)
        record["declared_environment"] = {k: env[k] for k in ("ELAN_TOOLCHAIN", "LEAN_NUM_THREADS",
                                                            "LAKE_ARTIFACT_CACHE", "LAKE_NO_CACHE", "LAKE_RESTORE_ARTIFACTS")}
        record["filesystem_type"] = capture(["stat", "-f", "-c", "%T", work])
        record["cpu_model"] = next((l.split(":", 1)[1].strip() for l in Path("/proc/cpuinfo").read_text()
                                    .splitlines() if l.startswith("model name")), None)
        record["slurm_allocation"] = {k: os.getenv("SLURM_" + k) for k in (
            "JOB_CPUS_PER_NODE", "JOB_NUM_NODES", "CPUS_PER_TASK", "MEM_PER_NODE", "MEM_PER_CPU")}
        stock = [str(lake), "build", *p["targets"]]
        if a.mode in ("warm", "edit", "cached_dependencies"):
            if a.mode == "cached_dependencies" and not deps:
                raise ValueError("cached_dependencies requires dependency packages")
            patch = p.get("edit_patch") if a.mode == "edit" else None
            patchfile = trial / "edit.patch"
            if patch:
                delta = subprocess.check_output([*GIT, "diff", "--no-ext-diff", "--binary", "--full-index",
                                                 patch["parent"], patch["commit"]], cwd=work)
                patchfile.write_bytes(delta)
                if digest(patchfile) != patch["sha256"]:
                    raise ValueError("upstream patch digest mismatch")
                command([*GIT, "apply", "--reverse", patchfile], work, log)
            command(stock, work, log, env)
            if a.mode == "cached_dependencies":
                shutil.rmtree(work / ".lake/build")
                if (trial / "lake-cache").is_dir():
                    shutil.rmtree(trial / "lake-cache")
                if not any(dest.glob("*/.lake/build/lib/lean/**/*.olean")):
                    raise ValueError("dependency artifacts were not materialized during preparation")
            if patch:
                command([*GIT, "apply", patchfile], work, log)
            elif a.mode == "edit":
                command([*GIT, "checkout", "--detach", "-q", p["revision"]], work, log)
        inputs = generation(work, p, p["revision"])
        if a.mode == "edit":
            record["edit_precondition"] = p.get("edit_patch") or {"edit_base": base}
        record["generation"] = inputs
        record["generation_id"] = identity(inputs)
        cache_before = {str(path.relative_to(work)): digest(path) for path in sorted(work.rglob("*.olean"))
                        if ".lake" in path.relative_to(work).parts}
        save(trial / "initial-oleans.json", cache_before)
        record["initial_olean_manifest_digest"] = identity(cache_before)
        if a.mode in ("cold", "remote_restore") and cache_before:
            raise ValueError("unexpected pre-existing .olean files in cold worktree")
        argv = stock if a.system == "stock" else [
            str(pinned_lev), "lakefleet", "build", "--nodes", str(a.nodes), "--jobs-per-node",
            str(a.cpus // a.threads), "--threads-per-job", str(a.threads),
            *(["--events", str(trial / "actions.jsonl")] if a.events else []), "--", *p["targets"]]
        env["LEV_FLEET_GENERATION"] = record["generation_id"]
        env["LEV_FLEET_RUN_ID"] = rid
        record.update(command_argv=argv, stage="build", raw_logs=["prepare.log", "lake-help.log", "build.log"])
        save(trial / "run.json", record)
        start = time.monotonic()
        try:
            command(argv, work, trial / "build.log", env)
        finally:
            record["stage_durations_seconds"]["build"] = time.monotonic() - start
        generation(work, p, p["revision"])
        record["terminal_status"] = "built"
        record["stage"] = "complete"
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        record.update(terminal_status="failed", status_reason=str(exc), exit_code=getattr(exc, "returncode", None))
        raise
    finally:
        save(trial / "run.json", record)
    return trial


def check(trial):
    record = read(trial / "run.json")
    if record["terminal_status"] != "built":
        raise ValueError("a successful measured build is required")
    work = trial / "workspace"
    if (trial / "project.json").exists():
        p = read(trial / "project.json")
        if identity(p) != record["project_manifest_digest"]:
            raise ValueError("stored project manifest changed")
    else:
        p = project(record["project_id"])
    if p["revision"] != record["repository_revision"] or p["targets"] != record["target_spec"]:
        raise ValueError("project manifest no longer matches run")
    generation(work, p, p["revision"])
    lake = Path(capture(["elan", "which", "lake"], work, {**os.environ, "ELAN_TOOLCHAIN": p["toolchain"]}))
    if digest(lake) != record["binary_digests"]["lake"]:
        raise ValueError("Lake binary changed after build")
    checks = trial / ("check-" + uuid.uuid4().hex)
    checks.mkdir()
    receipt = {"run_id": record["run_id"], "generation_id": record["generation_id"], "status": "incomplete"}
    env = {**os.environ, **record["declared_environment"], "LAKE_CACHE_DIR": str(trial / "lake-cache")}
    try:
        command([lake, "--no-build", "build", *p["targets"]], work, checks / "freshness.log", env)
        receipt["freshness"] = "passed"
        save(checks / "artifacts.json", artifacts(work))
        for index, args in enumerate(p["checks"]):
            command([lake, *args], work, checks / f"project-test-{index}.log", env)
        generation(work, p, p["revision"])
        receipt.update(status="passed", project_checks=p["checks"])
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        receipt.update(status="failed", status_reason=str(exc))
        raise
    finally:
        save(checks / "receipt.json", receipt)
        print(checks, flush=True)


def submit(a):
    exp, site = config(a.experiment), config(a.site)
    jobs = []
    if exp["repetitions"] < 1 or not a.lev or not Path(a.lev).is_file():
        raise ValueError("supply a built --lev and a positive repetition count")
    project(exp["project"], a.projects)
    for variant in exp["variants"]:
        for mode in exp["modes"]:
            for _ in range(exp["repetitions"]):
                nodes, cpus = variant["nodes"], variant["cpus_per_node"]
                minutes = site["wall_minutes"]
                if min(nodes, cpus, minutes, exp["threads_per_job"]) < 1 or mode not in MODES:
                    raise ValueError("invalid experiment parameters")
                run_args = [sys.executable, str(Path(__file__).resolve()), "run", exp["project"],
                            "--projects", str(a.projects), "--store", str(a.store), "--out", str(a.out), "--lev", str(a.lev),
                            "--system", variant["system"], "--nodes", str(nodes), "--cpus", str(cpus),
                            "--threads", str(exp["threads_per_job"]), "--mode", mode, "--check-after"]
                if variant["system"] == "fleet" and exp.get("telemetry", True):
                    run_args.append("--events")
                options = ["sbatch", "--parsable", "--ntasks-per-node=1", f"--nodes={nodes}",
                           f"--cpus-per-task={cpus}", f"--time={minutes}", "--mem=" + site["memory_per_node"],
                           "--output=" + str(a.out / "slurm-%j.log")]
                for key in ("account", "partition", "constraint"):
                    if site.get(key):
                        options.append("--" + key + "=" + site[key])
                jobs.append((nodes * cpus * minutes, [*options, "--wrap", shlex.join(run_args)]))
    if not jobs or sum(j[0] for j in jobs) > 60 * site["budget_cpu_hours"]:
        raise ValueError("empty campaign or campaign exceeds its allocation budget")
    if not a.execute:
        for _, cmd in jobs:
            print(shlex.join(cmd))
        return
    import fcntl
    a.out.mkdir(parents=True, exist_ok=True)
    # Reserve the full wall limit before submission. A crash between sbatch and
    # its acknowledgment can lose a job ID, but cannot overspend on a retry.
    ledger = a.out / "reservations.jsonl"
    with ledger.open("a+") as out:
        fcntl.flock(out, fcntl.LOCK_EX)
        out.seek(0)
        reserved = sum(json.loads(line).get("cpu_minutes", 0) for line in out)
        if reserved + sum(cost for cost, _ in jobs) > 60 * site["budget_cpu_hours"]:
            raise ValueError(f"persistent campaign budget exceeded ({reserved} CPU-minutes reserved)")
        for cost, cmd in jobs:
            key = uuid.uuid4().hex
            out.write(json.dumps({"reservation": key, "cpu_minutes": cost, "command": cmd}) + "\n")
            out.flush()
            os.fsync(out.fileno())
            job = capture(cmd)
            out.write(json.dumps({"reservation": key, "job_id": job}) + "\n")
            out.flush()
            os.fsync(out.fileno())
            print(job, flush=True)


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="cmd", required=True)
    prep = subs.add_parser("prepare")
    execute = subs.add_parser("run")
    for cmd in (prep, execute):
        cmd.add_argument("project")
    scheduler = subs.add_parser("submit")
    for cmd in (prep, execute, scheduler):
        cmd.add_argument("--projects", type=lambda x: Path(x).resolve(), default=CONFIG / "projects.json")
        cmd.add_argument("--store", required=True, type=lambda x: Path(x).resolve())
    for cmd in (execute, scheduler):
        cmd.add_argument("--out", required=True, type=lambda x: Path(x).resolve())
        cmd.add_argument("--lev", type=lambda x: Path(x).resolve(), default=shutil.which("lev"))
    execute.add_argument("--mode", choices=MODES, required=True)
    execute.add_argument("--system", choices=("stock", "fleet"), required=True)
    execute.add_argument("--nodes", type=int, default=1)
    execute.add_argument("--cpus", type=int, required=True)
    execute.add_argument("--threads", type=int, default=1)
    execute.add_argument("--events", action="store_true")
    execute.add_argument("--check-after", action="store_true", help="validate after the timed run")
    scheduler.add_argument("--site", type=Path, required=True)
    scheduler.add_argument("--experiment", type=Path, required=True)
    scheduler.add_argument("--execute", action="store_true")
    verify = subs.add_parser("check")
    verify.add_argument("trial", type=lambda x: Path(x).resolve())
    a = parser.parse_args()
    if a.cmd == "check":
        check(a.trial)
    elif a.cmd == "prepare":
        prepare(a)
    elif a.cmd == "run":
        trial = run(a)
        if a.check_after:
            check(trial)
    else:
        submit(a)


if __name__ == "__main__":
    try:
        cli()
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
