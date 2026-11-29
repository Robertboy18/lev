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
COHORT = (CONFIG / "lean-toolchain").read_text().strip()
DRIVER_SOURCE = Path(__file__).read_bytes()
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
    if p["toolchain"] != COHORT:
        raise ValueError(f"the benchmark cohort requires {COHORT}")
    for pin in [p["revision"], p.get("edit_base", p["revision"])]:
        if not re.fullmatch("[0-9a-f]{40}", pin):
            raise ValueError(f"unresolved revision {pin}")
    if not isinstance(p.get("targets"), list) or not all(isinstance(t, str) and t for t in p["targets"]):
        raise ValueError("targets must be an explicit list")
    if not isinstance(p.get("checks"), list) or any(not isinstance(c, list) or not c or
            not all(isinstance(v, str) and v for v in c) for c in p["checks"]):
        raise ValueError("checks must contain Lake argument lists")
    if "edit_patch" in p:
        patch = p["edit_patch"]
        if any(not re.fullmatch("[a-f0-9]{40}", patch[k]) for k in ("parent", "commit")) or not re.fullmatch(
                "[a-f0-9]{64}", patch["sha256"]):
            raise ValueError("invalid edit patch provenance")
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
    entered = time.monotonic()
    rid = uuid.uuid4().hex
    trial = a.out / rid
    trial.mkdir(mode=0o700)
    work = trial / "workspace"
    (trial / "runner.py").write_bytes(DRIVER_SOURCE)
    log = trial / "prepare.log"
    record = {"schema_version": 1, "run_id": rid, "project_id": a.project, "system_variant": a.system,
              "cache_policy": a.mode, "stage": "prepare", "terminal_status": "incomplete",
              "stage_durations_seconds": {}, "hostname": socket.gethostname(),
              "start_time": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "shared_allocation": os.getenv("LEV_BENCH_SHARED_ALLOCATION") == "1",
              "slurm_driver_step_id": os.getenv("SLURM_STEP_ID"),
              "slurm_job_id": os.getenv("SLURM_JOB_ID"), "slurm_nodelist": os.getenv("SLURM_JOB_NODELIST"),
              "requested_nodes": a.nodes, "cpus_per_node": a.cpus, "threads_per_job": a.threads,
              "memory_per_job_mib": a.memory_per_job_mib, "memory_reserve_mib": a.memory_reserve_mib,
              "pipeline_imports": a.pipeline_imports, "native_driver": a.native_driver, "telemetry": a.events, "runner_sha256": hashlib.sha256(DRIVER_SOURCE).hexdigest(), "raw_logs": ["prepare.log"]}
    save(trial / "run.json", record)
    print(trial, flush=True)
    try:
        p = project(a.project, a.projects)
        save(trial / "project.json", p)
        record["runner_worktree_diff_sha256"] = hashlib.sha256(subprocess.check_output([*GIT, "diff", "--binary", "HEAD"], cwd=ROOT)).hexdigest()
        record["project_manifest_digest"] = identity(p)
        record.update(target_spec=p["targets"], checks=p["checks"], toolchain_name=p["toolchain"],
                      repository_revision=p["revision"], lakefleet_revision=capture([*GIT, "rev-parse", "HEAD"], ROOT))
        if p.get("unsupported_reason"):
            raise ValueError(p["unsupported_reason"])
        if a.nodes < 1 or a.cpus < 1 or a.threads < 1 or a.threads > a.cpus:
            raise ValueError("invalid resource request")
        if a.memory_per_job_mib is not None and (a.system != "fleet" or a.memory_per_job_mib < 1 or a.memory_reserve_mib < 0):
            raise ValueError("invalid Fleet memory admission settings")
        if a.memory_reserve_mib and not a.memory_per_job_mib:
            raise ValueError("memory reserve requires a per-job estimate")
        if (a.pipeline_imports or a.native_driver) and a.system != "fleet":
            raise ValueError("Lake driver options require Fleet")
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
               "MATHLIB_CACHE_DIR": str(trial / "mathlib-cache"),
               "LAKE_RESTORE_ARTIFACTS": "1", "LAKE_CACHE_DIR": str(trial / "lake-cache"), "LEV_CACHE_DIR": str(trial / "lev-cache")}
        for name in ("LEAN_PATH", "LEAN_SRC_PATH", "LEAN_SYSROOT", "LAKE_PACKAGES_DIR", "LAKE_OVERRIDE_LEAN"):
            if name in env:
                raise ValueError(f"unset {name} before a controlled run")
        toolroot = Path(capture(["elan", "which", "lean"], work, env)).parent
        lake = toolroot / "lake"
        binaries = {name: toolroot / name for name in ["lake", "lean", "leanir", "clang"]}
        binaries["libLake_shared"] = toolroot.parent / "lib/lean/libLake_shared.so"
        for lib in (toolroot.parent / "lib/lean").glob("libleanshared*.so"):
            binaries[lib.name] = lib
        if a.system == "fleet":
            if not a.lev or not Path(a.lev).is_file():
                raise ValueError("supply a built lev binary with --lev")
            # Copy the executable through one open file description so a new cargo build
            # replacing the source during preparation cannot change the executable measured.
            pinned_lev = trial / "lev"
            shutil.copy2(a.lev, pinned_lev)
            binaries["lev"] = pinned_lev
            info = subprocess.run([pinned_lev, "lakefleet", "runtime", "--json"], capture_output=True)
            record["embedded_runtime"] = json.loads(info.stdout)["data"] if info.returncode == 0 else None
        record["binary_digests"] = {key: digest(path) for key, path in binaries.items()}
        record["toolchain_version"] = capture([toolroot / "lean", "--version"], work, env)
        record["original_lev_path"] = str(a.lev) if a.system == "fleet" else None
        command([lake, "--help"], work, trial / "lake-help.log", env)
        command(["lscpu", "--json"], work, trial / "cpu-topology.log", env)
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
            seed = p.get("prepare_dependencies") if a.mode == "cached_dependencies" else None
            if seed:
                command([lake, *seed], work, log, env)
            else:
                command(stock, work, log, env)
            if a.mode == "cached_dependencies":
                if (work / ".lake/build").exists():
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
        inputs["compiler_digests"] = {name: sha for name, sha in record["binary_digests"].items() if name != "lev"}
        record["generation"] = inputs
        record["generation_id"] = identity(inputs)
        record["patch_digests"] = ([p["edit_patch"]["sha256"]] if a.mode == "edit" and p.get("edit_patch") else [])
        record["validation_policy_digest"] = identity({"targets": p["targets"], "checks": p["checks"],
                                                      "files": p.get("check_files", [])})
        cache_before = {str(path.relative_to(work)): digest(path) for path in sorted(work.rglob("*.olean"))
                        if ".lake" in path.relative_to(work).parts}
        save(trial / "initial-oleans.json", cache_before)
        record["initial_olean_manifest_digest"] = identity(cache_before)
        if a.mode in ("cold", "remote_restore") and cache_before:
            raise ValueError("unexpected pre-existing .olean files in cold worktree")
        argv = stock if a.system == "stock" else [
            str(pinned_lev), "lakefleet", "build", "--nodes", str(a.nodes), "--jobs-per-node",
            str(a.cpus // a.threads), "--threads-per-job", str(a.threads),
            *(["--memory-per-job-mib", str(a.memory_per_job_mib), "--memory-reserve-mib", str(a.memory_reserve_mib)]
              if a.memory_per_job_mib else []),
            *(["--pipeline-imports"] if a.pipeline_imports else []),
            *(["--native-driver"] if a.native_driver else []),
            *(["--events", str(trial / "actions.jsonl")] if a.events else []), "--", *p["targets"]]
        env["LEV_FLEET_GENERATION"] = record["generation_id"]
        env["LEV_FLEET_RUN_ID"] = rid
        record["stage_durations_seconds"]["prepare"] = time.monotonic() - entered
        record.update(command_argv=argv, stage="build", raw_logs=["prepare.log", "lake-help.log", "cpu-topology.log", "build.log"])
        save(trial / "run.json", record)
        start = time.monotonic()
        try:
            command(argv, work, trial / "build.log", env)
        finally:
            record["stage_durations_seconds"]["build"] = time.monotonic() - start
        generation(work, p, p["revision"])
        record["terminal_status"] = "built"
        record["exit_code"] = 0
        record["stage"] = "complete"
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        record.update(terminal_status="failed", status_reason=str(exc), exit_code=getattr(exc, "returncode", None))
        raise
    finally:
        total = time.monotonic() - entered
        record["stage_durations_seconds"].setdefault("prepare", total)
        record["stage_durations_seconds"]["total"] = total
        record["end_time"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        save(trial / "run.json", record)
    return trial


def check(trial, policy_projects=None):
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
    if policy_projects:
        updated = project(record["project_id"], policy_projects)
        if any(p.get(k) != updated.get(k) for k in ("toolchain", "revision", "repository", "targets", "checks")):
            raise ValueError("revalidation cannot substitute the project, command or target scope")
        p = updated
    generation(work, p, p["revision"])
    lake = Path(capture(["elan", "which", "lake"], work, {**os.environ, "ELAN_TOOLCHAIN": p["toolchain"]}))
    if digest(lake) != record["binary_digests"]["lake"]:
        raise ValueError("Lake binary changed after build")
    started = time.monotonic()
    checks = trial / ("check-" + uuid.uuid4().hex)
    checks.mkdir()
    receipt = {"run_id": record["run_id"], "generation_id": record["generation_id"], "status": "incomplete",
               "validation_policy_digest": identity({"checks": p["checks"], "files": p.get("check_files", [])})}
    env = {**os.environ, **record["declared_environment"], "LAKE_CACHE_DIR": str(trial / "lake-cache")}
    receipt["stage"] = "freshness"
    save(checks / "receipt.json", receipt)
    try:
        command([lake, "--no-build", "build", *p["targets"]], work, checks / "freshness.log", env)
        receipt.update(freshness="passed", stage="artifact_inventory")
        save(checks / "receipt.json", receipt)
        save(checks / "artifacts.json", artifacts(work))
        receipt["stage"] = "project_checks"
        save(checks / "receipt.json", receipt)
        for index, args in enumerate(p["checks"]):
            command([lake, *args], work, checks / f"project-test-{index}.log", env)
        generation(work, p, p["revision"])
        products = {}
        for name in p.get("check_files", []):
            path = work / name
            if not path.is_file() or not path.stat().st_size:
                raise ValueError(f"project test did not produce {name}")
            products[name] = digest(path)
        receipt.update(status="passed", stage="complete", project_checks=p["checks"], checked_products=products)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        receipt.update(status="failed", status_reason=str(exc))
        raise
    finally:
        receipt["elapsed_seconds"] = time.monotonic() - started
        save(checks / "receipt.json", receipt)
        print(checks, flush=True)


def experiment_runs(a):
    exp = config(a.experiment)
    runs = []
    if exp["repetitions"] < 1 or not a.lev or not Path(a.lev).is_file():
        raise ValueError("supply a built --lev and a positive repetition count")
    project(exp["project"], a.projects)
    for variant in exp["variants"]:
        if variant["system"] not in ("stock", "fleet") or variant["system"] == "stock" and variant["nodes"] != 1:
            raise ValueError("invalid experiment variant")
        if exp["threads_per_job"] > variant["cpus_per_node"]:
            raise ValueError("threads exceed per-node CPUs")
        for mode in exp["modes"]:
            for _ in range(exp["repetitions"]):
                nodes, cpus = variant["nodes"], variant["cpus_per_node"]
                if min(nodes, cpus, exp["threads_per_job"]) < 1 or mode not in MODES:
                    raise ValueError("invalid experiment parameters")
                run_args = [sys.executable, str(Path(__file__).resolve()), "run", exp["project"],
                            "--projects", str(a.projects), "--store", str(a.store), "--out", str(a.out), "--lev", str(a.lev),
                            "--system", variant["system"], "--nodes", str(nodes), "--cpus", str(cpus),
                            "--threads", str(exp["threads_per_job"]), "--mode", mode, "--check-after"]
                for option in ("pipeline_imports", "native_driver"):
                    if variant.get(option, False):
                        if variant["system"] != "fleet":
                            raise ValueError("Lake driver options require a Fleet variant")
                        run_args.append("--" + option.replace("_", "-"))
                if variant.get("memory_per_job_mib"):
                    run_args.extend(["--memory-per-job-mib", str(variant["memory_per_job_mib"]),
                                     "--memory-reserve-mib", str(variant.get("memory_reserve_mib", 0))])
                if variant["system"] == "fleet" and variant.get("telemetry", exp.get("telemetry", True)):
                    run_args.append("--events")
                runs.append((variant["system"], nodes, cpus, run_args))
    if not runs:
        raise ValueError("empty experiment")
    return runs


def submit(a):
    site = config(a.site)
    minutes = site["wall_minutes"]
    if minutes < 1:
        raise ValueError("invalid wall limit")
    jobs = []
    for _, nodes, cpus, run_args in experiment_runs(a):
        options = ["sbatch", "--parsable", "--ntasks-per-node=1", f"--nodes={nodes}",
                   f"--cpus-per-task={cpus}", f"--time={minutes}", "--mem=" + site["memory_per_node"],
                   "--output=" + str(a.out / "slurm-%j.log")]
        for key in ("account", "partition", "constraint", "nodelist", "dependency"):
            if site.get(key):
                options.append("--" + key + "=" + site[key])
        jobs.append((nodes * cpus * minutes, [*options, "--wrap", shlex.join(run_args)]))
    submit_reserved(jobs, site, a.out, a.execute)


def within_allocation(a):
    # One outer step pins the driver, preparation and post-build checks to a CPU
    # node even if salloc left the user's shell on a login node. Fleet's inner
    # srun can share that driver step's CPUs. Runs are strictly sequential.
    runs = experiment_runs(a)
    job = a.job_id or os.getenv("SLURM_JOB_ID")
    step_env = ["env", "SLURM_OVERLAP=1", "LEV_BENCH_SHARED_ALLOCATION=1"]
    if a.execute:
        if not job:
            raise ValueError("within-allocation --execute requires an existing Slurm job ID")
        # Some Slurm installations narrow JOB_NODELIST to the outer one-node
        # step and omit JOB_NUM_NODES. Ask the scheduler for the real envelope.
        description = capture(["scontrol", "-d", "-o", "show", "job", str(job)])
        fields = dict(part.split("=", 1) for part in description.split() if "=" in part)
        if fields["JobState"] != "RUNNING":
            raise ValueError("the requested allocation is not running")
        nodes = int(fields["NumNodes"])
        bounds = [int(fields[key]) for key in ("MinCPUsNode", "CPUs/Task") if fields.get(key, "").isdigit()]
        # An exclusive or multi-task job can own more CPUs than its requested
        # task size. Detailed records group nodes with identical CPU ID sets.
        assigned = re.findall(r"\bCPU_IDs=(\S+)", description)
        if assigned and all(re.fullmatch(r"\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*", ids) for ids in assigned):
            counts = []
            for ids in assigned:
                count = 0
                for item in ids.split(","):
                    limits = item.split("-")
                    count += int(limits[-1]) - int(limits[0]) + 1
                counts.append(count)
            bounds.append(min(counts))
        cpus = max(bounds, default=1)
        if any(n > nodes or c > cpus for _, n, c, _ in runs):
            raise ValueError("one or more variants exceeds the active allocation")
        step_env += [f"SLURM_JOB_NUM_NODES={nodes}", f"SLURM_NNODES={nodes}",
                     "SLURM_JOB_NODELIST=" + fields["NodeList"], "SLURM_NODELIST=" + fields["NodeList"]]
    for _, _, cpus, argv in runs:
        command = ["srun", *([f"--jobid={job}"] if job else []), "--overlap", "--exact", "--nodes=1",
                   "--ntasks=1", "--cpu-bind=cores", "--export=ALL", f"--cpus-per-task={cpus}",
                   *step_env, *argv]
        print(shlex.join(command), flush=True)
        if a.execute:
            subprocess.run(command, check=True)


def submit_reserved(jobs, site, output, execute):
    if not jobs or sum(j[0] for j in jobs) > 60 * site["budget_cpu_hours"]:
        raise ValueError("empty campaign or campaign exceeds its allocation budget")
    if not execute:
        for _, cmd in jobs:
            print(shlex.join(cmd))
        return
    import fcntl
    output.mkdir(parents=True, exist_ok=True)
    # Reserve the full wall limit before submission. A crash between sbatch and
    # its acknowledgment can lose a job ID, but cannot overspend on a retry.
    ledger = output / "reservations.jsonl"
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


def history(a):
    """Replay adjacent upstream revisions in one private incremental checkout."""
    specs = config(a.projects)["projects"]
    if not specs:
        raise ValueError("empty chronological sample")
    if len({p["repository"] for p in specs.values()}) != 1:
        raise ValueError("one project per history run")
    if a.system == "fleet" and (not a.lev or not os.environ.get("SLURM_JOB_ID")):
        raise ValueError("Fleet history needs a built binary and a Slurm allocation")
    if a.nodes < 1 or a.cpus < 1 or a.system == "stock" and a.nodes != 1:
        raise ValueError("invalid history resource shape")
    if os.getenv("SLURM_JOB_ID") and (a.nodes > int(os.environ["SLURM_JOB_NUM_NODES"])
                                     or a.cpus > int(os.getenv("SLURM_CPUS_PER_TASK", "1"))):
        raise ValueError("history exceeds allocation")
    a.out.mkdir(parents=True, exist_ok=True)
    root = a.resume or a.out / ("history-" + uuid.uuid4().hex)
    if a.resume:
        if root.parent != a.out or not root.name.startswith("history-"):
            raise ValueError("resume must identify a history trial under the specified output directory")
    else:
        root.mkdir(mode=0o700)
    print(root, flush=True)
    import fcntl
    with (root / "controller.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        history_work(a, root, specs)


def history_work(a, root, specs):
    if a.resume and read(root / "projects.json") != config(a.projects):
        raise ValueError("resume project selection differs")
    if not a.resume:
        save(root / "projects.json", config(a.projects))
    work = root / "workspace"
    log = root / "acquire.log"
    if not re.fullmatch("[0-9a-f]{40}", a.tip):
        raise ValueError("history acquisition tip must be a full SHA")
    if a.resume:
        ledger = read(root / "history.json")
    else:
        ledger = {name: {"status": "unknown", "reason": "pending"} for name in specs}
        save(root / "history.json", ledger)
        first = next(iter(specs.values()))
        command([*GIT, "init", "-q", work], root, log)
        command([*GIT, "remote", "add", "origin", first["repository"]], work, log)
        command([*GIT, "fetch", "--no-tags", "--depth", str(a.window + 1), "origin", a.tip], work, log)
    env = {**os.environ, "ELAN_TOOLCHAIN": COHORT, "LAKE_NO_CACHE": "1",
           "LAKE_ARTIFACT_CACHE": "0", "LAKE_RESTORE_ARTIFACTS": "1", "LEAN_NUM_THREADS": str(a.cpus),
           "LEV_CACHE_DIR": str(root / "lev-cache"), "LAKE_CACHE_DIR": str(root / "lake-cache"),
           "MATHLIB_CACHE_DIR": str(root / "mathlib-cache")}
    lake = capture(["elan", "which", "lake"], env=env)
    lev = root / "lev"
    if a.system == "fleet" and not a.resume:
        shutil.copy2(a.lev, lev)
    settings = {"schema_version": 1, "tip": a.tip, "window": a.window,
         "system": a.system, "nodes": a.nodes, "cpus_per_node": a.cpus,
         "slurm_job_id": os.getenv("SLURM_JOB_ID"), "lake_sha256": digest(Path(lake)),
         "lev_sha256": digest(lev) if lev.exists() else None,
         "runner_sha256": digest(Path(__file__)), "revision": capture([*GIT, "rev-parse", "HEAD"], ROOT)}
    if a.resume:
        previous = read(root / "configuration.json")
        if any(settings[k] != previous[k] for k in ("tip", "window", "system", "nodes", "cpus_per_node",
                                                      "lake_sha256", "lev_sha256")):
            raise ValueError("resume execution settings differ")
        old_job = previous.get("slurm_job_id")
        if old_job and old_job != os.getenv("SLURM_JOB_ID") and old_job in capture(
                ["squeue", "-h", "-u", str(os.getuid()), "-o", "%i"]).splitlines():
            raise ValueError("original Slurm allocation is still active")
        save(root / ("resume-" + uuid.uuid4().hex + ".json"), settings)
    else:
        save(root / "configuration.json", settings)
    active_deps = None
    unavailable_deps = {}
    for name, p in specs.items():
        if not re.fullmatch("[A-Za-z0-9_-]+", name):
            raise ValueError("unsafe revision identifier")
        row = ledger[name]
        if row["status"] == "built_and_current":
            continue
        trial = root / name
        if trial.exists():
            trial = root / (name + "-retry-" + uuid.uuid4().hex)
        trial.mkdir()
        save(trial / "prior-status.json", row)
        row["attempt_dir"] = trial.name
        row.update(status="incomplete", reason=None, stage="parent", revision=p["revision"],
                   edit_base=p["edit_base"], project=name)
        save(root / "history.json", ledger)
        try:
            if p["toolchain"] != env["ELAN_TOOLCHAIN"]:
                raise ValueError(f"history outside the {COHORT} cohort")
            command([*GIT, "checkout", "--detach", "-q", p["edit_base"]], work, trial / "parent.log")
            manifest = read(work / "lake-manifest.json")
            key = identity(manifest)
            if key in unavailable_deps:
                row.update(status="blocked", reason=unavailable_deps[key])
                continue
            if a.resume and active_deps is None:
                # Reuse only complete, clean, revision-matching Git checkouts. Lake
                # validates any retained build products when building this parent below.
                try:
                    generation(work, p, p["edit_base"])
                except (OSError, ValueError, subprocess.CalledProcessError):
                    pass
                else:
                    active_deps = key
            if key != active_deps:
                base = package_dir(work, manifest)
                # This checkout and dependency directory belong exclusively to this fresh trial.
                if base.exists():
                    shutil.rmtree(base)
                base.mkdir(parents=True)
                for dep in packages(manifest):
                    import fcntl
                    a.store.mkdir(parents=True, exist_ok=True)
                    with (a.store / "prepare.lock").open("a") as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        mirror(a.store, dep["url"], [dep["rev"]], trial / "parent.log")
                    checkout(a.store, dep["url"], dep["rev"], base / dep["name"], trial / "parent.log")
                if p.get("prepare_dependencies"):
                    try:
                        command([lake, *p["prepare_dependencies"]], work, trial / "parent.log", env)
                    except subprocess.CalledProcessError as exc:
                        unavailable_deps[key] = str(exc)
                        raise
                active_deps = key
            generation(work, p, p["edit_base"])
            command([lake, "build", *p["targets"]], work, trial / "parent.log", env)
            command([*GIT, "checkout", "--detach", "-q", p["revision"]], work, trial / "parent.log")
            inputs = generation(work, p, p["revision"])
            if identity(read(work / "lake-manifest.json")) != key:
                raise ValueError("dependency transition outside fixed-dependency replay")
            row.update(stage="measured_build", generation=inputs, targets=p["targets"])
            cmd = [lake, "build", *p["targets"]] if a.system == "stock" else [
                str(lev), "lakefleet", "build", "--nodes", str(a.nodes), "--jobs-per-node", str(a.cpus),
                "--events", str(trial / "actions.jsonl"), "--", *p["targets"]]
            row["command_argv"] = cmd
            start = time.monotonic()
            try:
                command(cmd, work, trial / "build.log", {**env, "LEV_FLEET_GENERATION": identity(inputs),
                                                        "LEV_FLEET_RUN_ID": name})
            finally:
                row["build_seconds"] = time.monotonic() - start
            row["stage"] = "freshness"
            command([lake, "--no-build", "build", *p["targets"]], work, trial / "freshness.log", env)
            generation(work, p, p["revision"])
            row.update(status="built_and_current", stage="complete")
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
            row.update(status="failed", reason=str(exc))
        finally:
            save(root / "history.json", ledger)
    if any(r["status"] != "built_and_current" for r in ledger.values()):
        raise ValueError("history contains failed or unfinished revisions; see history.json")


def settle(root):
    """Credit unused reservation time only after sacct reports a final allocation."""
    import fcntl
    path = root / "reservations.jsonl"
    with path.open("r+") as out:
        fcntl.flock(out, fcntl.LOCK_EX)
        data = [json.loads(line) for line in out]
        reservations = {r["reservation"]: r for r in data if "command" in r}
        settled = {r["reservation"] for r in data if "actual_cpu_seconds" in r}
        pending = [r for r in data if "job_id" in r and r["reservation"] not in settled]
        if not pending:
            return
        jobs = sorted({r["job_id"].split(";")[0] for r in pending})
        # A single scheduler snapshot avoids a database connection per allocation.
        # A failed query leaves every unconfirmed reservation charged.
        snapshot = {}
        for start in range(0, len(jobs), 100):
            query = ",".join(jobs[start:start + 100])
            for attempt in range(3):
                try:
                    raw = capture(["sacct", "-n", "-P", "-j", query, "--format=JobIDRaw,State,CPUTimeRAW"])
                    break
                except subprocess.CalledProcessError:
                    if attempt == 2:
                        raise
                    time.sleep(1 + attempt)
            for line in raw.splitlines():
                job_id, state, seconds = line.split("|")[:3]
                if job_id in jobs:
                    if job_id in snapshot:
                        raise ValueError(f"ambiguous Slurm allocation accounting for {job_id}")
                    snapshot[job_id] = state, seconds
        for entry in pending:
            job = entry["job_id"].split(";")[0]
            if job not in snapshot or entry["reservation"] in settled:
                continue
            state, seconds = snapshot[job]
            if state.split()[0].rstrip("+") not in {"COMPLETED", "FAILED", "CANCELLED", "TIMEOUT", "OUT_OF_MEMORY",
                                       "NODE_FAIL", "BOOT_FAIL", "DEADLINE", "PREEMPTED"}:
                continue
            actual = int(seconds)
            charged = (actual + 59) // 60
            r = reservations[entry["reservation"]]
            adjustment = {"reservation": entry["reservation"], "actual_cpu_seconds": actual,
                          "cpu_minutes": charged - r["cpu_minutes"], "slurm_state": state}
            out.write(json.dumps(adjustment) + "\n")
            out.flush()
            os.fsync(out.fileno())
            settled.add(entry["reservation"])
            print(job, actual, "allocated CPU-seconds", flush=True)


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="cmd", required=True)
    prep = subs.add_parser("prepare")
    execute = subs.add_parser("run")
    for cmd in (prep, execute):
        cmd.add_argument("project")
    validate = subs.add_parser("validate")
    validate.add_argument("projects", type=Path, nargs="?", default=CONFIG / "projects.json")
    scheduler = subs.add_parser("submit")
    allocated = subs.add_parser("within-allocation", help="run a matrix sequentially in the current Slurm job")
    for cmd in (prep, execute, scheduler, allocated):
        cmd.add_argument("--projects", type=lambda x: Path(x).resolve(), default=CONFIG / "projects.json")
        cmd.add_argument("--store", required=True, type=lambda x: Path(x).resolve())
    for cmd in (execute, scheduler, allocated):
        cmd.add_argument("--out", required=True, type=lambda x: Path(x).resolve())
        cmd.add_argument("--lev", type=lambda x: Path(x).resolve(), default=shutil.which("lev"))
    execute.add_argument("--mode", choices=MODES, required=True)
    execute.add_argument("--system", choices=("stock", "fleet"), required=True)
    execute.add_argument("--nodes", type=int, default=1)
    execute.add_argument("--cpus", type=int, required=True)
    execute.add_argument("--threads", type=int, default=1)
    execute.add_argument("--pipeline-imports", action="store_true")
    execute.add_argument("--native-driver", action="store_true")
    execute.add_argument("--memory-per-job-mib", type=int)
    execute.add_argument("--memory-reserve-mib", type=int, default=0)
    execute.add_argument("--events", action="store_true")
    execute.add_argument("--check-after", action="store_true", help="validate after the timed run")
    allocated.add_argument("--job-id", help="reuse this running job (defaults to SLURM_JOB_ID)")
    scheduler.add_argument("--site", type=Path, required=True)
    for cmd in (scheduler, allocated):
        cmd.add_argument("--experiment", type=Path, required=True)
        cmd.add_argument("--execute", action="store_true")
    replay = subs.add_parser("history")
    replay.add_argument("--projects", required=True, type=lambda x: Path(x).resolve())
    replay.add_argument("--out", required=True, type=lambda x: Path(x).resolve())
    replay.add_argument("--store", required=True, type=lambda x: Path(x).resolve())
    replay.add_argument("--tip", required=True)
    replay.add_argument("--window", type=int, default=140)
    replay.add_argument("--system", choices=("stock", "fleet"), required=True)
    replay.add_argument("--nodes", type=int, default=1)
    replay.add_argument("--cpus", type=int, required=True)
    replay.add_argument("--lev", type=lambda x: Path(x).resolve())
    replay.add_argument("--resume", type=lambda x: Path(x).resolve(), help="continue an inactive history trial")
    replay.add_argument("--submit-site", type=Path, help="submit this history as one budgeted Slurm job")
    balance = subs.add_parser("settle")
    balance.add_argument("out", type=Path)
    verify = subs.add_parser("check")
    verify.add_argument("trial", type=lambda x: Path(x).resolve())
    verify.add_argument("--policy-projects", type=Path, help="explicitly recheck expected products using this manifest")
    a = parser.parse_args()
    if a.cmd == "validate":
        names = config(a.projects)["projects"]
        for name in names:
            project(name, a.projects)
        print(f"{len(names)} stable project manifests validated")
    elif a.cmd == "history":
        if a.submit_site:
            site = config(a.submit_site)
            argv = [sys.executable, str(Path(__file__).resolve()), "history", "--projects", str(a.projects),
                    "--store", str(a.store), "--out", str(a.out), "--tip", a.tip, "--window", str(a.window),
                    "--system", a.system, "--nodes", str(a.nodes), "--cpus", str(a.cpus)]
            if a.lev:
                argv.extend(["--lev", str(a.lev)])
            if a.resume:
                argv.extend(["--resume", str(a.resume)])
            opts = ["sbatch", "--parsable", "--ntasks-per-node=1", f"--nodes={a.nodes}",
                    f"--cpus-per-task={a.cpus}", "--time=" + str(site["wall_minutes"]),
                    "--mem=" + site["memory_per_node"], "--output=" + str(a.out / "slurm-%j.log")]
            for key in ("account", "partition", "constraint"):
                if site.get(key):
                    opts.append("--" + key + "=" + site[key])
            submit_reserved([(a.nodes * a.cpus * site["wall_minutes"], opts + ["--wrap", shlex.join(argv)])],
                            site, a.out, True)
        else:
            history(a)
    elif a.cmd == "settle":
        settle(a.out)
    elif a.cmd == "check":
        check(a.trial, a.policy_projects)
    elif a.cmd == "prepare":
        prepare(a)
    elif a.cmd == "run":
        trial = run(a)
        if a.check_after:
            check(trial)
    elif a.cmd == "within-allocation":
        within_allocation(a)
    else:
        submit(a)


if __name__ == "__main__":
    try:
        cli()
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
