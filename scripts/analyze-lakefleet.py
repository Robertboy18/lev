#!/usr/bin/env python3
"""Reconcile LakeFleet runs and reproduce tables from their raw evidence."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path
import gzip
import hashlib
import io
import os
import tempfile
import statistics
import subprocess
import tarfile
import sys


def read(path):
    return json.loads(path.read_bytes())


NEXT = {"enqueue": {"dispatch"}, "dispatch": {"worker_start"}, "worker_start": {"process_exit"},
        "process_exit": {"staged", "terminal"}, "staged": {"published", "terminal"}, "published": {"terminal"}}


def reconcile(path):
    active, started, ended = {}, set(), set()
    actions, nodes, reasons = Counter(), Counter(), Counter()
    terminal, runs = set(), set()
    cpu = peak = published = queue_ns = 0
    bytes_staged = 0
    process_ns = publication_ns = 0
    steps, staged_digests = {}, {}
    generations = set()
    for line_no, line in enumerate(path.read_text().splitlines(), 1):
        e = json.loads(line)
        if e["schema_version"] != 1:
            raise ValueError("unknown event schema")
        kind, attempt, action = e["event_type"], e["attempt_id"], e["action_id"]
        runs.add(e["run_id"])
        generations.add(e.get("generation_id"))
        key = attempt, action
        if kind == "step_start":
            if attempt in started:
                raise ValueError("duplicate step_start")
            started.add(attempt)
            steps[attempt] = {"clock": e["clock_domain"], "step_start": e["monotonic_ns"]}
            continue
        if kind == "worker_registered" and attempt in started and attempt not in ended:
            continue
        if kind in ("workers_ready", "lake_start", "lake_exit") and attempt in started and attempt not in ended:
            times = steps[attempt]
            if kind in times or e["clock_domain"] != times["clock"]:
                raise ValueError("duplicate or cross-clock stage observation")
            times[kind] = e["monotonic_ns"]
            continue
        if kind == "step_end":
            if attempt not in started and e["exit_code"] == 0:
                raise ValueError("successful step lacked startup")
            if attempt in ended or any(k[0] == attempt for k in active):
                raise ValueError("step ended with outstanding actions or twice")
            ended.add(attempt)
            continue
        if attempt not in started or attempt in ended or not action:
            raise ValueError(f"unregistered attempt/action at line {line_no}")
        if kind == "enqueue" and key not in active and key not in terminal:
            active[key] = (kind, e["monotonic_ns"], e["clock_domain"], None)
            continue
        if key not in active:
            raise ValueError(f"unknown or completed action at line {line_no}")
        prior, when, clock, verdict = active[key]
        interrupted = kind == "terminal" and e["status_reason"] == "step_interrupted"
        if not interrupted and (kind not in NEXT[prior] or clock != e["clock_domain"]
                                or when > e["monotonic_ns"]):
            raise ValueError(f"invalid transition {prior} to {kind} at line {line_no}")
        if kind == "dispatch":
            actions[e["action_kind"]] += 1
            nodes[e["worker_id"]] += 1
            queue_ns += e["monotonic_ns"] - when
        elif kind == "process_exit":
            process_ns += e["monotonic_ns"] - when
            cpu += e["cpu_seconds"]
            peak = max(peak, e["peak_rss_bytes"])
            verdict = e["status_reason"]
        elif kind == "staged":
            if verdict != "success":
                raise ValueError("failed compiler attempted publication")
            staged_digests[key] = e.get("output_manifest_digest")
            bytes_staged += e["bytes_written"]
        elif kind == "published":
            publication_ns += e["monotonic_ns"] - when
            if staged_digests[key] != e.get("output_manifest_digest"):
                raise ValueError("published manifest differs from staged manifest")
            published += 1
        elif kind == "terminal":
            reason = e["status_reason"]
            if not interrupted and (reason == "success" and prior != "published" or
                                    reason != verdict and reason != "publication_rejected"):
                raise ValueError("terminal outcome inconsistent with compiler/publication")
            reasons[reason] += 1
            terminal.add(key)
            staged_digests.pop(key, None)
            del active[key]
            continue
        active[key] = (kind, e["monotonic_ns"], e["clock_domain"], verdict)
    if active or not ended or started - ended or len(runs) != 1 or len(generations) != 1:
        raise ValueError(f"incomplete event stream ({len(active)} open actions)")
    timings = {key: {label: (t[right] - t[left]) / 1e9 for label, left, right in
                        (("worker_startup_seconds", "step_start", "workers_ready"),
                         ("lake_seconds", "lake_start", "lake_exit")) if left in t and right in t}
               for key, t in steps.items()}
    return {"compiler_wall_seconds_sum": process_ns / 1e9, "publication_seconds_sum": publication_ns / 1e9,
            "staged_artifact_bytes": bytes_staged, "attempt_timings": timings, "run_id": runs.pop(), "action_kinds": dict(actions), "by_node": dict(nodes),
            "terminal_reasons": dict(reasons), "published_actions": published,
            "observed_compiler_cpu_seconds": cpu, "peak_single_compiler_rss_bytes": peak or None,
            "wrapper_queue_seconds_sum": queue_ns / 1e9}


def accounting(run):
    job = run["slurm_job_id"]
    if not job:
        raise ValueError("no Slurm allocation")
    fields = "JobIDRaw,State,ExitCode,ElapsedRaw,AllocCPUS,CPUTimeRAW,TotalCPU,MaxRSS,NodeList"
    raw = subprocess.check_output(["sacct", "-n", "-P", "-j", str(job), "--format", fields], text=True)
    rows = list(csv.DictReader(raw.splitlines(), fieldnames=fields.split(","), delimiter="|"))
    allocation = next((r for r in rows if r["JobIDRaw"] == str(job)), None)
    if not allocation or allocation["State"].split()[0] in ("RUNNING", "PENDING", "COMPLETING"):
        raise ValueError("final allocation accounting is unavailable")
    classifications = {"OUT_OF_MEMORY": "oom", "TIMEOUT": "allocation_timeout", "CANCELLED": "canceled",
                       "NODE_FAIL": "node_loss", "PREEMPTED": "preempted"}
    def outcome(row):
        return classifications.get(row["State"].split()[0].rstrip("+"))
    findings = {r["JobIDRaw"]: outcome(r) for r in rows if outcome(r)}
    primary = outcome(allocation)
    if primary is None and "oom" in findings.values():
        primary = "oom"
    return {"scope": "entire allocation including preparation and checks", "rows": rows,
            "resource_outcome": primary, "resource_outcome_by_job_or_step": findings,
            "allocated_cpu_seconds": int(allocation["CPUTimeRAW"])}


def receipt(path):
    r = read(path / "receipt.json")
    if r["status"] != "passed" or r.get("freshness") != "passed":
        raise ValueError("incomplete correctness receipt")
    return r, read(path / "artifacts.json")


def compare(left, right, summary=False):
    a, aa = receipt(left)
    b, bb = receipt(right)
    x, y = (read(p.parent / "run.json") for p in (left, right))
    for k in ["generation_id", "target_spec", "cache_policy", "checks", "toolchain_name"]:
        if x[k] != y[k]:
            raise ValueError(f"incomparable runs: {k}")
    for name in set(x["binary_digests"]) | set(y["binary_digests"]):
        if name != "lev" and x["binary_digests"].get(name) != y["binary_digests"].get(name):
            raise ValueError(f"incomparable binary: {name}")
    if a.get("validation_policy_digest") != b.get("validation_policy_digest"):
        raise ValueError("receipt validation policies differ")
    if a["generation_id"] != x["generation_id"] or b["generation_id"] != y["generation_id"]:
        raise ValueError("receipt generation mismatch")
    diff = {"left_only": sorted(aa.keys() - bb.keys()), "right_only": sorted(bb.keys() - aa.keys()),
            "different_bytes": sorted(k for k in aa.keys() & bb.keys() if aa[k] != bb[k])}
    output = diff
    if summary:
        output = {"left_files": len(aa), "right_files": len(bb),
                  "left_only": len(diff["left_only"]), "right_only": len(diff["right_only"]),
                  "matching_bytes": sum(aa[k] == bb[k] for k in aa.keys() & bb.keys()),
                  "different_bytes_by_suffix": dict(sorted(Counter(
                      Path(k).suffix for k in diff["different_bytes"]).items()))}
    print(json.dumps({"left": a["run_id"], "right": b["run_id"], **output}, indent=2))
    return int(any(diff.values()))


def index(root, path):
    entries = []
    for source in sorted(root.glob("*/run.json")):
        r = read(source)
        if r["run_id"] != source.parent.name:
            raise ValueError("run id differs from directory")
        checks = [read(p / "receipt.json") if (p / "receipt.json").is_file() else {"status": "incomplete"}
                  for p in sorted(source.parent.glob("check-*")) if p.is_dir()]
        event_file = source.parent / "actions.jsonl"
        events = trace_error = None
        if event_file.exists() or r.get("telemetry") and r["terminal_status"] == "built":
            try:
                events = reconcile(event_file)
            except (OSError, ValueError, KeyError) as exc:
                if r["terminal_status"] == "built":
                    raise
                trace_error = str(exc)
            if events and events["run_id"] != r["run_id"]:
                raise ValueError("trace run id differs from recorded build")
        account = source.parent / "accounting.json"
        cost = read(account)["allocated_cpu_seconds"] if account.exists() else None
        entries.append({"revision": r.get("repository_revision"), "targets": r.get("target_spec"),
                        "threads_per_job": r.get("threads_per_job"), "telemetry": r.get("telemetry"),
                        "pipeline_imports": r.get("pipeline_imports", False), "native_driver": r.get("native_driver", False),
                        "memory_per_job_mib": r.get("memory_per_job_mib"), "binary_digests": r.get("binary_digests"),
                        "trace_error": trace_error, "toolchain": r.get("toolchain_name"), "allocated_cpu_seconds": cost, "run_id": r["run_id"], "project": r["project_id"], "mode": r["cache_policy"],
                        "system": r["system_variant"], "nodes": r["requested_nodes"],
                        "cpus_per_node": r["cpus_per_node"], "job": r["slurm_job_id"],
                        "status": r["terminal_status"], "reason": r.get("status_reason"),
                        "seconds": r["stage_durations_seconds"].get("build"),
                        "checks": [c["status"] for c in checks], "events": events})
    if not entries:
        raise ValueError("no raw runs found")
    with path.open("x") as f:
        json.dump(entries, f, indent=2)
        f.write("\n")


def profile(run_dir, graph):
    """Weight the observed elaboration DAG by coordinator-observed compiler time."""
    from graphlib import TopologicalSorter
    r = read(run_dir / "run.json")
    events = run_dir / "actions.jsonl"
    result = reconcile(events)
    if result["run_id"] != r["run_id"] or r["terminal_status"] != "built" or len(result["attempt_timings"]) != 1:
        raise ValueError("a complete, single-attempt Fleet build is required")
    if not any(read(p).get("status") == "passed" for p in run_dir.glob("check-*/receipt.json")):
        raise ValueError("a passing correctness receipt is required")
    graph_data = read(graph)
    if graph_data["schema"] != "lev.cli.inspect.imports/v2" or graph_data["data"]["warnings"]:
        raise ValueError("an unambiguous import map from lev inspect imports is required")
    imports = graph_data["data"]["imports"]
    modules, starts, durations, finish, timeline = {}, {}, {}, {}, []
    for line in events.open():
        e = json.loads(line)
        k, action = e["event_type"], e["action_id"]
        if k == "dispatch" and e["action_kind"] == "lean":
            modules[action] = e["module"]
        if action not in modules:
            continue
        if k == "worker_start":
            starts[action] = e["monotonic_ns"]
            timeline.append((e["monotonic_ns"], 1))
        if k == "process_exit":
            m = modules[action]
            if m not in imports or m in durations or e["status_reason"] != "success":
                raise ValueError(f"missing, failed or repeated elaboration for {m}")
            durations[m] = e["monotonic_ns"] - starts[action]
            finish[m] = e["monotonic_ns"]
            timeline.append((e["monotonic_ns"], -1))
    if not durations:
        raise ValueError("no elaboration actions in trace")
    deps = {m: set(imports[m]).intersection(durations) for m in durations}
    spans, depth, parent = {}, {}, {}
    for m in TopologicalSorter(deps).static_order():
        prior = max(sorted(deps[m]), key=spans.get, default=None)
        if any(finish[p] > finish[m] - durations[m] for p in deps[m]):
            raise ValueError(f"imports disagree with the measured execution order for {m}")
        parent[m] = prior
        spans[m] = durations[m] + (spans[prior] if prior else 0)
        depth[m] = 1 + max((depth[p] for p in deps[m]), default=0)
    end = max(sorted(spans), key=spans.get)
    chain = []
    tail = end
    while tail is not None:
        chain.append(tail)
        tail = parent[tail]
    live = peak = 0
    for _, delta in sorted(timeline):
        live += delta
        peak = max(peak, live)
    print(json.dumps({"run_id": r["run_id"], "scope": "observed elaboration and direct module imports",
          "imports_sha256": hashlib.sha256(graph.read_bytes()).hexdigest(),
          "observed_modules": len(durations), "observed_edges": sum(map(len, deps.values())),
          "roots_within_observed_work": sum(not d for d in deps.values()), "max_chain_modules": max(depth.values()),
          "total_compiler_wall_seconds": sum(durations.values()) / 1e9,
          "weighted_chain_seconds": spans[end] / 1e9, "max_concurrent_compilers": peak,
          "time_weighted_chain": list(reversed(chain))}, indent=2))


def report(path):
    entries = read(path)
    if not entries:
        raise ValueError("empty result index")
    groups = {}
    excluded = []
    for r in entries:
        if r["status"] != "built" or "passed" not in r["checks"]:
            excluded.append((r["run_id"], r["status"], r.get("reason") or "no passing correctness receipt"))
            continue
        key = (r["project"], r.get("revision"), tuple(r.get("targets") or []), r["mode"], r["system"],
               r["nodes"], r["cpus_per_node"], r.get("threads_per_job"), r.get("telemetry"),
               r.get("memory_per_job_mib"), r.get("pipeline_imports", False), r.get("native_driver", False),
               json.dumps(r.get("binary_digests"), sort_keys=True))
        groups.setdefault(key, []).append(r)
    print("| Project | Cache | System | Nodes × CPUs | Runs | Build seconds, median [min, max] | Allocated CPU-seconds | Run IDs |")
    print("| --- | --- | --- | --- | ---: | ---: | ---: | --- |")
    for key, rows in sorted(groups.items(), key=lambda x: repr(x[0])):
        project, _, _, mode, system, n, c, _, events, memory, pipeline, native, _ = key
        seconds = [r["seconds"] for r in rows]
        if any(v is None for v in seconds):
            raise ValueError("missing build duration in completed group")
        cost = [r.get("allocated_cpu_seconds") for r in rows]
        csum = "unavailable" if None in cost else str(sum(cost))
        ids = ", ".join(r["run_id"] for r in rows)
        setting = system + (" + events" if events else "") + (f" ({memory} MiB/slot)" if memory else "")
        if pipeline:
            setting += " + import pipelining"
        if native:
            setting += " + native driver"
        print(f"| {project} | {mode} | {setting} | {n} × {c} | {len(rows)} | "
              f"{statistics.median(seconds):.1f} [{min(seconds):.1f}, {max(seconds):.1f}] | {csum} | {ids} |")
    if excluded:
        print("\n### Runs without a passing receipt\n")
        for rid, status, reason in excluded:
            print(f"- {rid} — {status}. {reason}")


def histories(stock, fleet, census):
    folders = [stock, fleet]
    configs = [read(r / "configuration.json") for r in folders]
    sample = read(census)
    specs = [read(r / "projects.json")["projects"] for r in folders]
    ids = [sample["project"] + "-" + x["revision"] for x in sample["revisions"] if x["included"]]
    if (specs[0] != specs[1] or set(ids) != set(specs[0]) or len(ids) != len(set(ids))
            or [c["system"] for c in configs] != ["stock", "fleet"]
            or any(c["tip"] != sample["tip"] for c in configs)
            or configs[0]["lake_sha256"] != configs[1]["lake_sha256"]):
        raise ValueError("different chronological samples, toolchains or systems")
    ledgers = [read(r / "history.json") for r in folders]
    if any(set(ledger) != set(ids) for ledger in ledgers):
        raise ValueError("missing revision records")
    pairs = []
    for key in ids:
        l, r = [ledger[key] for ledger in ledgers]
        matched = l["status"] == r["status"] == "built_and_current"
        if matched and any(l[k] != r[k] for k in ("generation", "targets", "edit_base", "revision")):
            raise ValueError(f"mismatched build scope at {key}")
        if matched:
            for folder, row in zip(folders, (l, r)):
                if not (folder / row.get("attempt_dir", key) / "freshness.log").is_file():
                    raise ValueError(f"missing ordinary Lake freshness evidence at {key}")
        pairs.append({"revision": specs[0][key]["revision"], "parent": specs[0][key]["edit_base"],
                      "stock_status": l["status"], "fleet_status": r["status"],
                      "stock_seconds": l.get("build_seconds"), "fleet_seconds": r.get("build_seconds"),
                      "both_current": matched})
    passed = [p for p in pairs if p["both_current"]]
    stats = {kind: {"median_seconds": statistics.median(p[kind + "_seconds"] for p in passed),
                    "total_seconds": sum(p[kind + "_seconds"] for p in passed)}
             for kind in ("stock", "fleet")} if passed else None
    print(json.dumps({"project": sample["project"], "tip": sample["tip"], "selected": len(ids), "matched": len(passed),
                      "scope": "paired parent-to-child build wall time with ordinary Lake freshness",
                      "jobs": [c["slurm_job_id"] for c in configs], "matched_times": stats, "pairs": pairs}, indent=2))


def run_files(root):
    run = read(root / "run.json")
    if root.name != run["run_id"]:
        raise ValueError("run directory identity mismatch")
    selected = {root / "run.json"}
    for name in ("actions.jsonl", "prepare.log", "lake-help.log", "build.log", "project.json",
                 "initial-oleans.json", "edit.patch", "accounting.json", "cpu-topology.log", "runner.py"):
        if (root / name).is_file():
            selected.add(root / name)
    for check in root.glob("check-*"):
        if check.is_dir():
            selected.update(check.glob("*.log"))
            selected.update(p for p in (check / "receipt.json", check / "artifacts.json") if p.is_file())
    return selected


def history_files(root):
    configuration = root / "configuration.json"
    records = read(root / "history.json")
    selected = {configuration, root / "history.json", root / "projects.json", root / "acquire.log"}
    selected.update(root.glob("resume-*.json"))
    for name in records:
        if Path(name).name != name or name in (".", "..") or not name:
            raise ValueError("invalid history record name")
        for trial in [root / name, *root.glob(name + "-retry-*")]:
            selected.update(p for p in (trial / n for n in
                ("prior-status.json", "parent.log", "build.log", "freshness.log", "actions.jsonl")) if p.is_file())
    return selected


def candidate_files(root):
    trace = read(root / "trace.json")
    if (root / "search.json").exists():
        command = [str(Path(__file__).with_name("search-lakefleet.py")), str(root), "--verify"]
        policy = "search.json"
    else:
        command = [str(Path(__file__).with_name("candidate-lakefleet.py")), "verify", str(root),
                   "--corpus", trace.get("corpus", "control")]
        policy = "service.json"
    subprocess.run([sys.executable, "-B", *command], check=True, stdout=subprocess.DEVNULL)
    selected = {root / "trace.json", root / policy, root / "prime.log"}
    for candidate in trace["arrivals"]:
        path = root / candidate["id"]
        selected.add(path / "receipt.json")
        for obligation in read(path / "receipt.json")["obligations"].values():
            selected.add(path / obligation["log"])
        selected.update(p for p in (path / "seed-check.log", path / "policy-output.json",
                                    path / "actions.jsonl") if p.is_file())
        workspace = path / "workspace"
        selected.update(workspace / n for n in ("Challenge.lean", "Submitted.lean", "Policy.lean",
                                                "lakefile.toml", "lean-toolchain"))
        compiled = workspace / ".lake/build/lib/lean/Submitted.olean"
        if compiled.is_file():
            selected.add(compiled)
    return selected


def package(runs, output, kind="run"):
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / "evidence.tar.gz"
        write_package(runs, staged, {"run": run_files, "history": history_files, "candidates": candidate_files}[kind])
        os.link(staged, output)


def write_package(runs, output, select):
    """Preserve only benchmark evidence. Never package checkouts, caches or environment dumps."""
    with output.open("xb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w|") as archive:
            files = {}
            for root in sorted(runs, key=lambda p: p.name):
                for path in sorted(select(root)):
                    data = path.read_bytes()
                    name = root.name + "/" + path.relative_to(root).as_posix()
                    if name in files:
                        raise ValueError(f"duplicate package entry {name}")
                    files[name] = hashlib.sha256(data).hexdigest()
                    member = tarfile.TarInfo(name)
                    member.size = len(data)
                    archive.addfile(member, io.BytesIO(data))
            data = (json.dumps(files, indent=2, sort_keys=True) + "\n").encode()
            member = tarfile.TarInfo("SHA256.json")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))


def verify_package(path):
    """Rehash the stream in place, without extracting archive members."""
    actual = {}
    expected = None
    with tarfile.open(path, mode="r|gz") as archive:
        for member in archive:
            name = member.name
            if not member.isfile() or Path(name).is_absolute() or ".." in Path(name).parts:
                raise ValueError(f"unexpected archive member {name}")
            contents = archive.extractfile(member)
            if name == "SHA256.json":
                if expected is not None:
                    raise ValueError("duplicate digest manifest")
                expected = json.load(contents)
            else:
                if name in actual:
                    raise ValueError(f"duplicate archive member {name}")
                h = hashlib.sha256()
                while chunk := contents.read(1024 * 1024):
                    h.update(chunk)
                actual[name] = h.hexdigest()
    if not actual or actual != expected:
        raise ValueError("archive contents differ from the digest manifest")
    print(f"Verified {len(actual)} evidence files.")


def plot(index_file, output):
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt
    data = read(index_file)
    projects = {r["project"] for r in data}
    if len(projects) != 1:
        raise ValueError("provide one project per figure")
    modes = sorted({r["mode"] for r in data})
    fig, axes = plt.subplots(1, len(modes), figsize=(4 * len(modes), 3.3), squeeze=False)
    for mode, ax in zip(modes, axes[0]):
        rows = [r for r in data if r["mode"] == mode]
        if any(r["status"] != "built" or "passed" not in r["checks"] for r in rows):
            raise ValueError("figure requires completed checks for every input; record exclusions explicitly")
        shapes = sorted({(r["system"], r["nodes"], r["cpus_per_node"]) for r in rows}, reverse=True)
        for y, (system, nodes, cpus) in enumerate(shapes):
            seconds = [r["seconds"] for r in rows if (r["system"], r["nodes"], r["cpus_per_node"]) ==
                       (system, nodes, cpus)]
            ax.scatter(seconds, [y] * len(seconds), color="#245775", zorder=3)
        ax.set_yticks(range(len(shapes)), [f"{s} {n} × {c}" for s, n, c in shapes])
        ax.set(xlabel="Build time (seconds)", title=mode, xlim=(0, None))
        ax.grid(axis="x", alpha=0.25)
    cohort = {r.get("toolchain") for r in data}
    if len(cohort) != 1:
        raise ValueError("mixed toolchains in figure inputs")
    version = cohort.pop()
    fig.suptitle(next(iter(projects)) + (" · " + version if version else ""))
    fig.tight_layout()
    fig.savefig(output, dpi=160)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmds = parser.add_subparsers(dest="cmd", required=True)
    for name in ("events", "account"):
        cmds.add_parser(name).add_argument("file", type=Path)
    diff = cmds.add_parser("compare")
    diff.add_argument("left", type=Path)
    diff.add_argument("right", type=Path)
    diff.add_argument("--summary", action="store_true", help="count matching files and group differences by suffix")
    cmds.add_parser("verify-package").add_argument("archive", type=Path)
    inv = cmds.add_parser("index")
    inv.add_argument("runs", type=Path)
    inv.add_argument("output", type=Path)
    pack = cmds.add_parser("package")
    pack.add_argument("--kind", choices=("run", "history", "candidates"), default="run")
    pack.add_argument("output", type=Path)
    pack.add_argument("runs", nargs="+", type=Path)
    paired = cmds.add_parser("histories")
    paired.add_argument("stock", type=Path)
    paired.add_argument("fleet", type=Path)
    paired.add_argument("census", type=Path)
    graph = cmds.add_parser("profile")
    graph.add_argument("run", type=Path)
    graph.add_argument("imports", type=Path, help="lev inspect imports --json for this completed workspace")
    summary = cmds.add_parser("report")
    summary.add_argument("index", type=Path)
    chart = cmds.add_parser("plot")
    chart.add_argument("index", type=Path)
    chart.add_argument("output", type=Path)
    a = parser.parse_args()
    if a.cmd == "verify-package":
        verify_package(a.archive)
        return 0
    if a.cmd == "package":
        package(a.runs, a.output, a.kind)
        return 0
    if a.cmd == "plot":
        plot(a.index, a.output)
        return 0
    if a.cmd == "histories":
        histories(a.stock, a.fleet, a.census)
        return 0
    if a.cmd == "profile":
        profile(a.run, a.imports)
        return 0
    if a.cmd == "report":
        report(a.index)
        return 0
    if a.cmd == "compare":
        return compare(a.left, a.right, a.summary)
    if a.cmd == "index":
        index(a.runs, a.output)
    else:
        print(json.dumps(reconcile(a.file) if a.cmd == "events" else accounting(read(a.file)), indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
