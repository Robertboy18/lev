#!/usr/bin/env python3
"""Closed-loop CPU proof search on a fixed challenge, using the candidate receipt verifier."""
import argparse
from concurrent.futures import as_completed
import json
import os
from pathlib import Path
import resource
import runpy
import shutil
import subprocess
import sys
import time
import uuid

C = runpy.run_path(str(Path(__file__).with_name("candidate-lakefleet.py")))
TACTICS = {"control": ["assumption", "rfl"], "itpeval-horn": ["rfl", "assumption", "solve_by_elim"]}


def specification(base, corpus, agent, step):
    # The trusted header fixes the type. Only this finite tactic grammar generates proof bodies.
    header = base["arrivals"][0]["source"].split(":=", 1)[0].rstrip()
    return {"id": f"agent-{agent}-attempt-{step + 1}",
            "source": header + " := by\n  " + TACTICS[corpus][step]}


def verify_search(root, base, binaries):
    config = C["load"](root / "search.json")
    trace = C["load"](root / "trace.json")
    corpus = config["corpus"]
    if {k: v for k, v in trace.items() if k != "arrivals"} != {k: v for k, v in base.items() if k != "arrivals"}:
        raise ValueError("search task or validation policy changed")
    arrivals = []
    state = {}
    for step in range(min(config["attempts_per_agent"], len(TACTICS[corpus]))):
        for agent in range(config["agents"]):
            if agent in state and state[agent] != "rejected":
                continue
            spec = specification(base, corpus, agent, step)
            arrivals.append(spec)
            state[agent] = C["verify"](root / spec["id"], trace, binaries)
    if trace["arrivals"] != arrivals or config["requested"] != len(arrivals):
        raise ValueError("feedback history differs from deterministic controller choices")
    executions = {C["load"](root / s["id"] / "receipt.json")["execution_id"] for s in arrivals}
    if len(executions) != config["executions"]:
        raise ValueError("execution count disagrees with subscriber receipts")
    solved = sum(v == "accepted" for v in state.values())
    if (config["agent_outcomes"] != {str(k): v for k, v in state.items()}
            or config["distinct_tasks_solved"] != int(solved > 0) or config["tactics"] != TACTICS[corpus]
            or config["agents_solved"] != solved or config["model_tokens"] != 0):
        raise ValueError("reported search coverage or token count differs")
    return config


def search(a, base, tools, binaries, env):
    root = a.root
    root.mkdir(parents=True, exist_ok=False)
    start = time.monotonic()
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    seed = root / "seed"
    seed.mkdir()
    for name in ("Challenge.lean", "lakefile.toml"):
        shutil.copyfile(C["fixture_file"](base, name), seed / name)
    (seed / "lean-toolchain").write_text(C["TOOLCHAIN"] + "\n")
    prime = C["invoke"]([tools / "lake", "build", "Challenge"], seed, env, root / "prime.log", a.timeout)
    if prime["exit_code"] != 0:
        raise ValueError("common challenge preparation failed")
    seed_digest = C["sha"]((seed / ".lake/build/lib/lean/Challenge.olean").read_bytes())
    trace = {**base, "arrivals": []}
    executions = root / "executions"
    executions.mkdir()
    service = C["Demand"](a.lanes)
    state = {}
    try:
        for step in range(min(a.attempts, len(TACTICS[a.corpus]))):
            subscribers = {}
            for agent in range(a.agents):
                if agent in state and state[agent] != "rejected":
                    continue
                spec = specification(base, a.corpus, agent, step)
                trace["arrivals"].append(spec)
                descriptor = [C["source"](spec), seed_digest, base["target"], base["allowed_axioms"],
                              C["sha"](C["fixture_file"](base, "Policy.lean").read_bytes()), binaries, a.timeout]
                key = C["identity"](descriptor if a.share else [spec["id"], descriptor])
                def perform(stop, spec=spec, key=key):
                    path = executions / (key + "-" + uuid.uuid4().hex)
                    C["candidate"](a, spec, trace, binaries, env, tools / "lake", tools / "leanchecker", path, seed, stop)
                    return path
                future = service.request(spec["id"], key, perform)
                subscribers.setdefault(future, []).append((agent, spec, key, time.monotonic() - start))
            for future in as_completed(subscribers):
                path = future.result()
                for agent, spec, key, submitted in subscribers[future]:
                    dest = root / spec["id"]
                    shutil.copytree(path, dest)
                    receipt = C["load"](dest / "receipt.json")
                    receipt.update(candidate_id=spec["id"], execution_id=path.name, execution_key=key,
                                   submitted_seconds=submitted, delivered_seconds=time.monotonic() - start)
                    C["write"](dest / "receipt.json", receipt)
                    state[agent] = C["verify"](dest, trace, binaries)
            if not subscribers:
                break
    finally:
        service.close()
        C["write"](root / "trace.json", trace)
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    summary = {"schema_version": 1, "generator": "deterministic tactic portfolio", "corpus": a.corpus,
               "tactics": TACTICS[a.corpus], "feedback": "advance only after a verified rejection",
               "agents": a.agents, "lanes": a.lanes, "attempts_per_agent": a.attempts,
               "per_process_timeout_seconds": a.timeout, "model_tokens": 0, "sharing": a.share,
               "requested": len(trace["arrivals"]), "executions": service.executions,
               "agents_solved": sum(s == "accepted" for s in state.values()),
               "distinct_tasks_solved": int("accepted" in state.values()), "agent_outcomes": state,
               "elapsed_seconds": time.monotonic() - start, "slurm_job_id": os.environ.get("SLURM_JOB_ID"),
               "child_cpu_seconds": after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime}
    C["write"](root / "search.json", summary)
    return verify_search(root, base, binaries)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=lambda s: Path(s).resolve())
    p.add_argument("--corpus", choices=TACTICS, default="itpeval-horn")
    p.add_argument("--share", action="store_true")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--agents", type=int, default=2)
    p.add_argument("--lanes", type=int, default=2)
    p.add_argument("--attempts", type=int, default=3)
    p.add_argument("--timeout", type=int, default=60)
    a = p.parse_args()
    if min(a.agents, a.lanes, a.attempts, a.timeout) < 1:
        p.error("limits must be positive")
    if a.verify:
        a.corpus = C["load"](a.root / "search.json")["corpus"]
    env = {**os.environ, "ELAN_TOOLCHAIN": C["TOOLCHAIN"], "LEAN_NUM_THREADS": "1",
           "LAKE_ARTIFACT_CACHE": "0", "LAKE_NO_CACHE": "1"}
    tools = Path(subprocess.check_output(["elan", "which", "lean"], env=env, text=True).strip()).parent
    binaries = {name: C["sha"]((tools / name).read_bytes()) for name in ("lake", "lean", "leanchecker")}
    directory = C["FIXTURE"] if a.corpus == "control" else C["FIXTURE"] / a.corpus
    base = C["load"](directory / "trace.json")
    a.system = "stock"
    print(json.dumps(verify_search(a.root, base, binaries) if a.verify else search(a, base, tools, binaries, env), indent=2))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
