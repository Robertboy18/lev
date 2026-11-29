#!/usr/bin/env python3
"""Replay the repository's controlled Lean 4.36 candidate trace and verify coverage receipts."""
import argparse
from collections import defaultdict
from concurrent.futures import as_completed
import hashlib
import json
import os
from pathlib import Path
import signal
import shutil
from lakefleet_demand import Demand
import subprocess
import sys
import time
import uuid

FIXTURE = Path(__file__).resolve().parents[1] / "benchmarks/lakefleet/candidates"
REQUIRED = ("build", "kernel", "statement", "axioms")
TOOLCHAIN = (FIXTURE.parent / "lean-toolchain").read_text().strip()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def identity(value):
    return sha(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def load(path):
    return json.loads(path.read_bytes())


def write(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    temp.replace(path)


def verdict(obligations):
    if any(x["status"] == "rejected" for x in obligations.values()):
        return "rejected"
    if any(x["status"] == "infrastructure_error" for x in obligations.values()):
        return "infrastructure_error"
    if set(obligations) != set(REQUIRED) or any(x["status"] != "passed" for x in obligations.values()):
        return "unknown"
    return "accepted"


def invoke(argv, work, env, path, timeout, stop=None):
    with path.open("xb") as log:
        start = time.monotonic()
        proc = subprocess.Popen(argv, cwd=work, env=env, start_new_session=True,
                                stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        until = start + timeout
        interrupted = None
        while True:
            left = until - time.monotonic()
            if left <= 0 or stop is not None and stop.is_set():
                interrupted = "timeout" if left <= 0 else "canceled"
                if proc.poll() is None:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                proc.wait()
                code = None
                break
            try:
                code = proc.wait(min(left, 0.2))
                break
            except subprocess.TimeoutExpired:
                continue
    return {"command": list(map(str, argv)), "exit_code": code, "seconds": time.monotonic() - start,
            "log": path.name, "log_sha256": sha(path.read_bytes()), "interrupted": interrupted}


def fixture_file(trace, name):
    if trace.get("corpus") == "itpeval-horn" and name == "Challenge.lean":
        return FIXTURE / "itpeval-horn" / name
    return FIXTURE / name


def source(spec):
    return "import Challenge\nnamespace Submitted\n" + spec["source"] + "\nend Submitted\n"


def binding(work, trace, binaries):
    sources = {p: sha((work / p).read_bytes()) for p in ("Challenge.lean", "Submitted.lean", "lakefile.toml",
                                                         "Policy.lean", "lean-toolchain")}
    return {"snapshot_digest": identity(sources), "proof_body_digest": sources["Submitted.lean"],
            "fixed_statement_digest": sources["Challenge.lean"], "policy_digest":
            identity([sources["Policy.lean"], trace["allowed_axioms"], trace["challenge"], trace["target"]]),
            "toolchain": TOOLCHAIN, "binary_digests": binaries, "target": trace["target"],
            "required_obligations": list(REQUIRED)}


def record(result, name, status, evidence):
    result["obligations"][name] = {"binding": identity(result["binding"]), "status": status, **evidence}


def verify(root, trace, binaries):
    r = load(root / "receipt.json")
    work = root / "workspace"
    spec = next(c for c in trace["arrivals"] if c["id"] == root.name)
    if (work / "Submitted.lean").read_text() != source(spec):
        raise ValueError("submitted proof differs from the declared candidate")
    for name in ("Challenge.lean", "Policy.lean", "lakefile.toml"):
        if (work / name).read_bytes() != fixture_file(trace, name).read_bytes():
            raise ValueError(f"trusted fixture differs: {name}")
    b = binding(work, trace, binaries)
    if r["binding"] != b:
        raise ValueError(f"{root.name}: input binding differs")
    if r["candidate_id"] != spec["id"] or r["task_id"] != trace.get("task_id", trace["challenge"]):
        raise ValueError("receipt candidate or challenge differs")
    obligations = r["obligations"]
    for name, item in obligations.items():
        if name not in REQUIRED or item["binding"] != identity(b):
            raise ValueError("wrong obligation or candidate binding")
        log = item["log"]
        expected_log = {"build": ("build.log", "seed-check.log"), "kernel": ("kernel.log",),
                        "statement": ("policy.log",), "axioms": ("policy.log",)}[name]
        if log not in expected_log:
            raise ValueError("unrelated evidence supplied for obligation")
        if Path(log).name != log or sha((root / log).read_bytes()) != item["log_sha256"]:
            raise ValueError("obligation evidence digest mismatch")
        if name == "build" and item["status"] == "passed" and log != "build.log":
            raise ValueError("a seed freshness receipt cannot discharge the candidate build")
        if item["status"] == "passed" and (item["exit_code"] != 0 or item.get("interrupted")):
            raise ValueError("successful receipt has a failing process")
    if any(obligations.get(name, {}).get("status") in ("passed", "rejected") for name in ("statement", "axioms")):
        decision = load(root / "policy-output.json")
        digest = sha((root / "policy-output.json").read_bytes())
        checks = {"statement": decision["statement_matches"] and decision["is_theorem"],
                  "axioms": set(decision["axioms"]) <= set(trace["allowed_axioms"])}
        for name, passed in checks.items():
            item = obligations[name]
            if item.get("decision_sha256") != digest or (item["status"] == "passed") != passed:
                raise ValueError("coverage receipt differs from policy decision")
    if "kernel" in obligations and obligations["kernel"].get("module_sha256") != sha(
            (work / ".lake/build/lib/lean/Submitted.olean").read_bytes()):
        raise ValueError("checker evidence refers to a different compiled proof")
    status = verdict(obligations)
    if r["status"] != status:
        raise ValueError("candidate verdict differs from required coverage")
    return status


def candidate(a, spec, trace, binaries, env, lake, checker, root, seed, stop):
    root.mkdir()
    work = root / "workspace"
    work.mkdir()
    for p in ("Challenge.lean", "Policy.lean", "lakefile.toml"):
        (work / p).write_bytes(fixture_file(trace, p).read_bytes())
    (work / "Submitted.lean").write_text(source(spec))
    (work / "lean-toolchain").write_text(TOOLCHAIN + "\n")
    shutil.copytree(seed / ".lake", work / ".lake")
    b = binding(work, trace, binaries)
    result = {"schema_version": 1, "candidate_id": spec["id"], "task_id": trace.get("task_id", trace["challenge"]),
              "binding": b, "obligations": {}, "status": "unknown", "system": a.system}
    start = time.monotonic()
    try:
        cmd = [str(lake), "build", "Submitted"] if a.system == "stock" else [
            str(a.lev), "lakefleet", "build", "--nodes", str(a.nodes), "--events", str(root / "actions.jsonl"),
            "--", "Submitted"]
        env = {**env, "LEV_FLEET_GENERATION": b["snapshot_digest"], "LEV_FLEET_RUN_ID": root.name}
        prime = invoke([lake, "--no-build", "build", "Challenge"], work, env, root / "seed-check.log", a.timeout, stop)
        if prime["exit_code"] != 0:
            record(result, "build", "infrastructure_error", prime)
            return
        run = invoke(cmd, work, env, root / "build.log", a.timeout, stop)
        code = run["exit_code"]
        failed_source = any("Submitted.lean:" in line and "error:" in line
                            for line in (root / "build.log").read_text(errors="replace").splitlines())
        status = ("passed" if code == 0 else "unknown" if code is None else
                  "rejected" if failed_source else "infrastructure_error")
        record(result, "build", status, run)
        if status != "passed":
            return
        run = invoke([str(lake), "env", str(checker), "Submitted"], work, env, root / "kernel.log", a.timeout, stop)
        run["module_sha256"] = sha((work / ".lake/build/lib/lean/Submitted.olean").read_bytes())
        # A nonzero checker process can reflect an infrastructure error. A
        # logically rejected verdict needs positive checker-specific evidence.
        code = run["exit_code"]
        record(result, "kernel", "passed" if code == 0 else "unknown" if code is None else "infrastructure_error", run)
        policy = invoke([str(lake), "env", "lean", "Policy.lean"], work, env, root / "policy.log", a.timeout, stop)
        if policy["exit_code"] != 0:
            record(result, "statement", "unknown" if policy["exit_code"] is None else "infrastructure_error", policy)
            return
        decision = load(work / ".lake/policy.json")
        write(root / "policy-output.json", decision)
        policy["decision_sha256"] = sha((root / "policy-output.json").read_bytes())
        record(result, "statement", "passed" if decision["statement_matches"] and decision["is_theorem"] else "rejected", policy)
        record(result, "axioms", "passed" if set(decision["axioms"]) <= set(trace["allowed_axioms"]) else "rejected", policy)
    finally:
        result.update(status=verdict(result["obligations"]), seconds=time.monotonic() - start)
        write(root / "receipt.json", result)


def replay(a, trace, binaries, env, tools):
    a.root.mkdir(parents=True, exist_ok=False)
    write(a.root / "trace.json", trace)
    seed = a.root / "seed"
    seed.mkdir()
    for f in ("lakefile.toml", "Challenge.lean"):
        shutil.copyfile(fixture_file(trace, f), seed / f)
    (seed / "lean-toolchain").write_text(TOOLCHAIN + "\n")
    start = time.monotonic()
    prime = invoke([tools / "lake", "build", "Challenge"], seed, env, a.root / "prime.log", a.timeout)
    if prime["exit_code"] != 0:
        raise ValueError("could not prepare the common immutable challenge")
    seed_digest = sha((seed / ".lake/build/lib/lean/Challenge.olean").read_bytes())
    executions = a.root / "executions"
    executions.mkdir()
    service = Demand(a.lanes)
    futures = defaultdict(list)
    try:
        for spec in trace["arrivals"]:
            # This reuse contract is restricted to the shipped closed fixture,
            # one coordinator environment, and one immutable toolchain per run.
            # No arbitrary Lake action or candidate-provided reuse key is accepted.
            descriptor = [source(spec), seed_digest, trace["target"], trace["allowed_axioms"],
                          sha((FIXTURE / "Policy.lean").read_bytes()), binaries,
                          a.system, a.nodes, a.timeout]
            key = identity(descriptor if a.share else [spec["id"], descriptor])
            def perform(stop, spec=spec, key=key):
                path = executions / (key + "-" + uuid.uuid4().hex)
                candidate(a, spec, trace, binaries, env, tools / "lake", tools / "leanchecker", path, seed, stop)
                return path
            submitted = time.monotonic() - start
            future = service.request(spec["id"], key, perform)
            futures[future].append((spec, key, submitted))
        for future in as_completed(futures):
            path = future.result()
            for spec, key, submitted in futures[future]:
                dest = a.root / spec["id"]
                shutil.copytree(path, dest)
                receipt = load(dest / "receipt.json")
                receipt.update(candidate_id=spec["id"], execution_id=path.name, execution_key=key,
                               submitted_seconds=submitted, delivered_seconds=time.monotonic() - start)
                write(dest / "receipt.json", receipt)
    finally:
        service.close()
        write(a.root / "service.json", {"schema_version": 1, "sharing": a.share, "lanes": a.lanes,
              "requested": len(trace["arrivals"]), "executions": service.executions, "seed": prime,
              "elapsed_seconds": time.monotonic() - start, "mode": "all arrivals at batch start"})


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["replay", "verify"])
    p.add_argument("root", type=lambda x: Path(x).resolve())
    p.add_argument("--system", choices=["stock", "fleet"], default="stock")
    p.add_argument("--nodes", type=int, default=1)
    p.add_argument("--lev", type=lambda x: Path(x).resolve())
    p.add_argument("--timeout", type=int, default=180)
    p.add_argument("--corpus", choices=["control", "itpeval-horn"], default="control")
    p.add_argument("--lanes", type=int, default=1, help="concurrent candidate executions")
    p.add_argument("--share", action="store_true", help="coalesce identical requests in this fixed trace")
    a = p.parse_args()
    if a.timeout < 1 or a.nodes < 1 or a.lanes < 1:
        p.error("use positive limits")
    if a.command == "replay" and a.system == "fleet" and (not a.lev or not os.getenv("SLURM_JOB_ID")):
        p.error("fleet replay requires --lev and a Slurm allocation")
    corpus = FIXTURE if a.corpus == "control" else FIXTURE / a.corpus
    trace = load(corpus / "trace.json")
    if trace["toolchain"] != TOOLCHAIN:
        raise ValueError("candidate corpus toolchain mismatch")
    env = {**os.environ, "ELAN_TOOLCHAIN": TOOLCHAIN, "LAKE_ARTIFACT_CACHE": "0", "LAKE_NO_CACHE": "1"}
    tools = Path(subprocess.check_output(["elan", "which", "lean"], env=env, text=True).strip()).parent
    binaries = {name: sha((tools / name).read_bytes()) for name in ("lake", "lean", "leanchecker")}
    if a.command == "replay":
        replay(a, trace, binaries, env, tools)
    if load(a.root / "trace.json") != trace:
        raise ValueError("fixed trace differs from the controller fixture")
    findings = []
    for spec in trace["arrivals"]:
        root = a.root / spec["id"]
        status = verify(root, trace, binaries)
        receipt = load(root / "receipt.json")
        findings.append({"candidate_id": spec["id"], "status": status, "expected": spec["expected"],
                         "seconds": receipt["seconds"], "coverage_key": identity(receipt["binding"])})
    print(json.dumps(findings, indent=2))
    return int(any(r["status"] != r["expected"] for r in findings))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
