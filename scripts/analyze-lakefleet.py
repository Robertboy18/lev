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
    steps = {}
    for line_no, line in enumerate(path.read_text().splitlines(), 1):
        e = json.loads(line)
        if e["schema_version"] != 1:
            raise ValueError("unknown event schema")
        kind, attempt, action = e["event_type"], e["attempt_id"], e["action_id"]
        runs.add(e["run_id"])
        key = attempt, action
        if kind == "step_start":
            if attempt in started:
                raise ValueError("duplicate step_start")
            started.add(attempt)
            steps[attempt] = {"clock": e["clock_domain"], "step_start": e["monotonic_ns"]}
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
            cpu += e["cpu_seconds"]
            peak = max(peak, e["peak_rss_bytes"])
            verdict = e["status_reason"]
        elif kind == "staged":
            if verdict != "success":
                raise ValueError("failed compiler attempted publication")
            bytes_staged += e["bytes_written"]
        elif kind == "published":
            published += 1
        elif kind == "terminal":
            reason = e["status_reason"]
            if not interrupted and (reason == "success" and prior != "published" or
                                    reason != verdict and reason != "publication_rejected"):
                raise ValueError("terminal outcome inconsistent with compiler/publication")
            reasons[reason] += 1
            terminal.add(key)
            del active[key]
            continue
        active[key] = (kind, e["monotonic_ns"], e["clock_domain"], verdict)
    if active or not ended or started - ended or len(runs) != 1:
        raise ValueError(f"incomplete event stream ({len(active)} open actions)")
    timings = {key: {label: (t[right] - t[left]) / 1e9 for label, left, right in
                        (("worker_startup_seconds", "step_start", "workers_ready"),
                         ("lake_seconds", "lake_start", "lake_exit")) if left in t and right in t}
               for key, t in steps.items()}
    return {"staged_artifact_bytes": bytes_staged, "attempt_timings": timings, "run_id": runs.pop(), "action_kinds": dict(actions), "by_node": dict(nodes),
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
    allocation = next((r for r in rows if r["JobIDRaw"] == job), None)
    if not allocation or allocation["State"].split()[0] in ("RUNNING", "PENDING", "COMPLETING"):
        raise ValueError("final allocation accounting is unavailable")
    outcome = {"OUT_OF_MEMORY": "oom", "TIMEOUT": "allocation_timeout", "CANCELLED": "canceled",
               "NODE_FAIL": "node_loss", "PREEMPTED": "preempted"}.get(allocation["State"].split()[0])
    return {"scope": "entire allocation including preparation and checks", "rows": rows, "resource_outcome": outcome,
            "allocated_cpu_seconds": int(allocation["CPUTimeRAW"])}


def receipt(path):
    r = read(path / "receipt.json")
    if r["status"] != "passed" or r.get("freshness") != "passed":
        raise ValueError("incomplete correctness receipt")
    return r, read(path / "artifacts.json")


def compare(left, right):
    a, aa = receipt(left)
    b, bb = receipt(right)
    x, y = (read(p.parent / "run.json") for p in (left, right))
    for k in ["generation_id", "target_spec", "cache_policy", "checks", "toolchain_name"]:
        if x[k] != y[k]:
            raise ValueError(f"incomparable runs: {k}")
    if a["generation_id"] != x["generation_id"] or b["generation_id"] != y["generation_id"]:
        raise ValueError("receipt generation mismatch")
    diff = {"left_only": sorted(aa.keys() - bb.keys()), "right_only": sorted(bb.keys() - aa.keys()),
            "different_bytes": sorted(k for k in aa.keys() & bb.keys() if aa[k] != bb[k])}
    print(json.dumps({"left": a["run_id"], "right": b["run_id"], **diff}, indent=2))
    return int(any(diff.values()))


def index(root, path):
    entries = []
    for source in sorted(root.glob("*/run.json")):
        r = read(source)
        if r["run_id"] != source.parent.name:
            raise ValueError("run id differs from directory")
        checks = [read(p) for p in sorted(source.parent.glob("check-*/receipt.json"))]
        event_file = source.parent / "actions.jsonl"
        events = None
        if event_file.exists() or r.get("telemetry") and r["terminal_status"] == "built":
            events = reconcile(event_file)
            if events["run_id"] != r["run_id"]:
                raise ValueError("trace run id differs from recorded build")
        account = source.parent / "accounting.json"
        cost = read(account)["allocated_cpu_seconds"] if account.exists() else None
        entries.append({"toolchain": r.get("toolchain_name"), "allocated_cpu_seconds": cost, "run_id": r["run_id"], "project": r["project_id"], "mode": r["cache_policy"],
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


def package(runs, output):
    with tempfile.TemporaryDirectory(dir=output.parent) as tmp:
        staged = Path(tmp) / "evidence.tar.gz"
        write_package(runs, staged)
        os.link(staged, output)


def write_package(runs, output):
    """Preserve only benchmark evidence. Never package checkouts, caches or environment dumps."""
    with output.open("xb") as raw, gzip.GzipFile(filename="", fileobj=raw, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w|") as archive:
            files = {}
            for root in runs:
                run = read(root / "run.json")
                if root.name != run["run_id"]:
                    raise ValueError("run directory identity mismatch")
                selected = {root / "run.json"}
                for name in ("actions.jsonl", "prepare.log", "lake-help.log", "build.log", "project.json",
                             "initial-oleans.json", "edit.patch", "accounting.json", "cpu-topology.log"):
                    if (root / name).is_file():
                        selected.add(root / name)
                for check in root.glob("check-*/receipt.json"):
                    selected.add(check)
                    selected.update(check.parent.glob("*.log"))
                    if (check.parent / "artifacts.json").is_file():
                        selected.add(check.parent / "artifacts.json")
                for path in sorted(selected):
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
    inv = cmds.add_parser("index")
    inv.add_argument("runs", type=Path)
    inv.add_argument("output", type=Path)
    pack = cmds.add_parser("package")
    pack.add_argument("output", type=Path)
    pack.add_argument("runs", nargs="+", type=Path)
    chart = cmds.add_parser("plot")
    chart.add_argument("index", type=Path)
    chart.add_argument("output", type=Path)
    a = parser.parse_args()
    if a.cmd == "package":
        package(a.runs, a.output)
        return 0
    if a.cmd == "plot":
        plot(a.index, a.output)
        return 0
    if a.cmd == "compare":
        return compare(a.left, a.right)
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
